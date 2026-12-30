(() => {
    if (window.self !== window.top) {
        console.log("Running inside an iframe, aborting payload.");
        return;
    }
    const fullUrl = window.location.href;
    console.log("Full URL:", fullUrl);
  
    if (!fullUrl.startsWith("http://127.0.0.1")) {
        // This means we shunted to a zoom.com url which means the meeting has ended.
        // Currently SDK does not give us any feedback on this.
        // window.ws may not be ready yet, so retry until the send succeeds.
        const trySendMeetingEnded = () => {
            try {
                window.ws.sendJson({
                    type: 'MeetingStatusChange',
                    change: 'meeting_ended',
                });
            } catch (e) {
                setTimeout(trySendMeetingEnded, 200);
            }
        };
        setTimeout(trySendMeetingEnded, 200);
    }
  })();

// Get the frontend tracking id for debugging
(() => {
    function interceptJsonpCallback(name) {
      Object.defineProperty(window, name, {
        configurable: true,
  
        set(originalCallback) {
          Object.defineProperty(window, name, {
            configurable: true,
            writable: true,
            value: function interceptedZoomJsonpResponse(payload) {
              try {
                window.ws?.sendJson({
                  type: 'ZoomFrontendTrackingId',
                  trackingId: payload?.result?.tid ?? 'No tracking id found'
                });
              } catch (e) {
                console.warn('ZoomFrontendTrackingId send failed', e);
              }

              return originalCallback.call(this, payload);
            },
          });
        },
  
        get() {
          return undefined;
        },
      });
    }
  
    interceptJsonpCallback("localJsonpCallback1");
  })();

// Captures per-participant webcam/screenshare video by periodically scanning
// Zoom <video-player> elements and reconciling that scan with active captures.
class PerParticipantVideoCaptureManager {
    constructor() {
        this.scanIntervalMs = 250;
        this.scanIntervalId = null;

        // captureKey ("<participantId>:webcam" | "<participantId>:screenshare") ->
        //   { participantId, isScreenShare, videoPlayer, targetCanvas, ctx,
        //     captureIntervalId, inFlight }
        this.activeCaptures = new Map();

        // Throttle state for throttledLogAndSend so that flapping/errored states
        // can't flood the JS console or the Python websocket every 250ms.
        // key -> { lastEmittedAt, suppressedCount }
        this.throttleIntervalMs = 5000;
        this.throttleState = new Map();

        // Once the current user has been observed in window.userManager.currentUsersMap,
        // we latch this to true so we don't re-scan the map on every tick.
        this.currentUserObserved = false;

        this.screenshotChain = Promise.resolve();
    }

    async runScreenshotExclusive(fn) {
        const previous = this.screenshotChain;
    
        let release;
        this.screenshotChain = new Promise(resolve => {
            release = resolve;
        });
    
        await previous;
    
        try {
            return await fn();
        } finally {
            release();
        }
    }

    hasCurrentUserJoined() {
        if (this.currentUserObserved) {
            return true;
        }

        const currentUsersMap = window.userManager?.currentUsersMap;
        if (!currentUsersMap) {
            return false;
        }

        for (const user of currentUsersMap.values()) {
            if (user?.isCurrentUser) {
                this.currentUserObserved = true;
                return true;
            }
        }

        return false;
    }

    makeThrottleKey(payload) {
        return [
            payload.type,
            payload.participantId ?? '',
            payload.isScreenShare ?? '',
        ].join('|');
    }

    throttledLogAndSend(payload) {
        const key = this.makeThrottleKey(payload);
        const now = Date.now();
        const state = this.throttleState.get(key) ?? { lastEmittedAt: 0, suppressedCount: 0 };

        if (now - state.lastEmittedAt < this.throttleIntervalMs) {
            state.suppressedCount += 1;
            this.throttleState.set(key, state);
            return;
        }

        const enriched = state.suppressedCount > 0
            ? { ...payload, suppressedSinceLastEmit: state.suppressedCount }
            : payload;

        console.log('[PerParticipantVideoCaptureManager]', enriched);
        window.ws?.sendJson?.(enriched);

        this.throttleState.set(key, { lastEmittedAt: now, suppressedCount: 0 });
    }

    start() {
        if (this.scanIntervalId) return;

        this.scan();
        this.scanIntervalId = setInterval(() => this.scan(), this.scanIntervalMs);
    }

    stop() {
        if (this.scanIntervalId) {
            clearInterval(this.scanIntervalId);
            this.scanIntervalId = null;
        }

        for (const captureKey of Array.from(this.activeCaptures.keys())) {
            this.stopCapture(captureKey);
        }
    }

    makeCaptureKey(participantId, isScreenShare) {
        return `${participantId}:${isScreenShare ? 'screenshare' : 'webcam'}`;
    }

    getParticipantInfo(videoPlayer) {
        const rawNodeId = videoPlayer.getAttribute('node-id');
        if (!rawNodeId) return null;

        const nodeId = Number.parseInt(rawNodeId, 10);
        if (Number.isNaN(nodeId)) return null;

        // node-id 1 is Zoom's virtual "active speaker" stream (used in speaker view, and in
        // gallery view when only one remote webcam is on). Its content follows the current
        // active speaker, so resolve the participant from the SSRC currently feeding it.
        if (nodeId === 1) {
            const activeSpeakerSsrc = videoPlayer.getCurrentMediaSDK?.()?.activeSpeakerSsrc;
            if (!activeSpeakerSsrc) return null;

            const participantId = (activeSpeakerSsrc >> 10 << 10).toString();
            return {
                nodeId,
                participantId,
                isScreenShare: false,
                captureKey: this.makeCaptureKey(participantId, false),
            };
        }

        const participantIdInteger = nodeId >> 10 << 10;
        const participantId = participantIdInteger.toString();
        const isScreenShare = nodeId !== participantIdInteger || videoPlayer.getAttribute('media-type') === 'share';

        return {
            nodeId,
            participantId,
            isScreenShare,
            captureKey: this.makeCaptureKey(participantId, isScreenShare),
        };
    }

    getSourceElements(videoPlayer) {
        const shadowRoot = videoPlayer.container?.shadowRoot;

        const sourceCanvas = shadowRoot?.querySelector('canvas');

        if (sourceCanvas) {
            return { sourceCanvas, sourceVideo: null };
        }

        const sourceVideo = videoPlayer.querySelector?.('video');
        if (sourceVideo) {
            return { sourceCanvas: null, sourceVideo };
        }

        return { sourceCanvas: null, sourceVideo: null };
    }

    getEligibleCaptureCandidates() {
        const candidatesByCaptureKey = new Map();

        if (!this.hasCurrentUserJoined()) {
            return candidatesByCaptureKey;
        }

        document.querySelectorAll('video-player').forEach(videoPlayer => {
            const participantInfo = this.getParticipantInfo(videoPlayer);
            if (!participantInfo) return;

            const { participantId, isScreenShare, captureKey } = participantInfo;

            const participantUser = window.userManager?.currentUsersMap?.get?.(participantId);
            if (!participantUser) {
                return;
            }

            if (participantUser.isCurrentUser) {
                return;
            }

            const { sourceCanvas, sourceVideo } = this.getSourceElements(videoPlayer);
            if (!sourceCanvas && !sourceVideo) {
                return;
            }

            const rect = videoPlayer.getBoundingClientRect();
            const area = rect.width * rect.height;

            const existingCandidate = candidatesByCaptureKey.get(captureKey);
            if (!existingCandidate || area > existingCandidate.area) {
                candidatesByCaptureKey.set(captureKey, {
                    captureKey,
                    participantId,
                    isScreenShare,
                    videoPlayer,
                    sourceType: sourceCanvas ? 'canvas' : 'video',
                    area,
                });
            }
        });

        return candidatesByCaptureKey;
    }

    scan() {
        try {
            const candidatesByCaptureKey = this.getEligibleCaptureCandidates();

            // Remove captures that no longer appear in the latest scan.
            for (const captureKey of Array.from(this.activeCaptures.keys())) {
                if (!candidatesByCaptureKey.has(captureKey)) {
                    this.stopCapture(captureKey);
                }
            }

            // Add new captures, or replace captures whose selected <video-player>
            // changed due to deduping / layout changes.
            for (const candidate of candidatesByCaptureKey.values()) {
                const existingCapture = this.activeCaptures.get(candidate.captureKey);

                if (!existingCapture) {
                    this.startCapture(candidate);
                    continue;
                }

                if (existingCapture.videoPlayer !== candidate.videoPlayer) {
                    this.stopCapture(candidate.captureKey);
                    this.startCapture(candidate);
                }
            }
        } catch (err) {
            this.throttledLogAndSend({
                type: 'ErrorCapturingPerParticipantVideo',
                error: err.message,
            });
        }
    }

    getSourceConfig(isScreenShare) {
        const videoConfig = window.initialData?.perParticipantRealtimeVideoConfiguration;
        if (!videoConfig) return null;

        return isScreenShare
            ? videoConfig.screenshare_configuration
            : videoConfig.webcam_configuration;
    }

    drawImageSourceLetterboxed({
        source,
        sourceWidth,
        sourceHeight,
        ctx,
        targetWidth,
        targetHeight,
    }) {
        if (!sourceWidth || !sourceHeight) {
            return false;
        }

        const srcAspect = sourceWidth / sourceHeight;
        const targetAspect = targetWidth / targetHeight;

        let drawW;
        let drawH;

        if (srcAspect > targetAspect) {
            drawW = targetWidth;
            drawH = Math.round(targetWidth / srcAspect);
        } else {
            drawH = targetHeight;
            drawW = Math.round(targetHeight * srcAspect);
        }

        const offsetX = Math.round((targetWidth - drawW) / 2);
        const offsetY = Math.round((targetHeight - drawH) / 2);

        ctx.fillStyle = 'black';
        ctx.fillRect(0, 0, targetWidth, targetHeight);

        ctx.drawImage(source, offsetX, offsetY, drawW, drawH);

        return true;
    }

    async drawSdkScreenshotLetterboxed({
        videoPlayer,
        isScreenShare,
        ctx,
        targetWidth,
        targetHeight,
    }) {
        const sdk = videoPlayer.render?.getSDK?.();
        if (!sdk || typeof sdk.ScreenShot !== 'function') {
            return false;
        }

        const nodeId = videoPlayer.getAttribute('node-id');
        if (!nodeId) {
            return false;
        }

        const blob = await this.runScreenshotExclusive(() =>
            sdk.ScreenShot(nodeId, isScreenShare ? 'sharing' : 'video')
        );
        if (!blob) {
            return false;
        }

        let bitmap = null;

        try {
            bitmap = await createImageBitmap(blob);

            return this.drawImageSourceLetterboxed({
                source: bitmap,
                sourceWidth: bitmap.width,
                sourceHeight: bitmap.height,
                ctx,
                targetWidth,
                targetHeight,
            });
        } finally {
            bitmap?.close?.();
        }
    }

    drawVideoElementLetterboxed({
        sourceVideo,
        ctx,
        targetWidth,
        targetHeight,
    }) {
        if (
            !sourceVideo.videoWidth ||
            !sourceVideo.videoHeight ||
            sourceVideo.readyState < 2
        ) {
            return false;
        }

        return this.drawImageSourceLetterboxed({
            source: sourceVideo,
            sourceWidth: sourceVideo.videoWidth,
            sourceHeight: sourceVideo.videoHeight,
            ctx,
            targetWidth,
            targetHeight,
        });
    }

    // Draws the current frame of a <video-player> into ctx, letterboxed to the target size.
    // Returns true if a frame was drawn.
    async drawVideoPlayerFrameLetterboxed({
        videoPlayer,
        isScreenShare,
        sourceCanvas,
        sourceVideo,
        ctx,
        targetWidth,
        targetHeight,
    }) {
        if (sourceCanvas?.isConnected) {
            return await this.drawSdkScreenshotLetterboxed({
                videoPlayer,
                isScreenShare,
                ctx,
                targetWidth,
                targetHeight,
            });
        }

        if (sourceVideo?.isConnected) {
            return this.drawVideoElementLetterboxed({
                sourceVideo,
                ctx,
                targetWidth,
                targetHeight,
            });
        }

        return false;
    }

    createTargetCanvas(targetWidth, targetHeight) {
        const targetCanvas = document.createElement('canvas');
        targetCanvas.width = targetWidth;
        targetCanvas.height = targetHeight;

        const ctx = targetCanvas.getContext('2d', { alpha: false });
        if (ctx) {
            ctx.imageSmoothingEnabled = true;
            ctx.imageSmoothingQuality = 'high';
        }

        return { targetCanvas, ctx };
    }

    // Captures a single frame from each eligible <video-player> right now, instead of streaming them.
    // videoConfig has the same shape as initialData.perParticipantRealtimeVideoConfiguration.
    async captureSnapshot(videoConfig) {
        const frames = [];

        for (const candidate of this.getEligibleCaptureCandidates().values()) {
            const { participantId, isScreenShare, videoPlayer } = candidate;
            const sourceConfig = isScreenShare
                ? videoConfig?.screenshare_configuration
                : videoConfig?.webcam_configuration;

            if (!sourceConfig?.enabled) continue;

            try {
                const targetWidth = sourceConfig.width;
                const targetHeight = sourceConfig.height;
                const { targetCanvas, ctx } = this.createTargetCanvas(targetWidth, targetHeight);
                if (!ctx) continue;

                const { sourceCanvas, sourceVideo } = this.getSourceElements(videoPlayer);
                const didDraw = await this.drawVideoPlayerFrameLetterboxed({
                    videoPlayer,
                    isScreenShare,
                    sourceCanvas,
                    sourceVideo,
                    ctx,
                    targetWidth,
                    targetHeight,
                });
                if (!didDraw) continue;

                const jpegQuality = (sourceConfig.jpeg_quality ?? 80) / 100;
                const base64 = targetCanvas.toDataURL('image/jpeg', jpegQuality).split(',', 2)[1];
                if (!base64) continue;

                frames.push({
                    participantId,
                    isScreenShare,
                    frame: base64,
                    width: targetWidth,
                    height: targetHeight,
                    timestamp: Date.now(),
                });
            } catch (err) {
                this.throttledLogAndSend({
                    type: 'PerParticipantVideoCaptureManagerCaptureSnapshotFrameError',
                    participantId,
                    isScreenShare,
                    error: err.message,
                });
            }
        }

        return frames;
    }

    startCapture({ captureKey, participantId, isScreenShare, videoPlayer, sourceType }) {
        const sourceConfig = this.getSourceConfig(isScreenShare);

        if (!sourceConfig?.enabled) {
            return;
        }

        const desiredFPS = sourceConfig.framerate || 1;
        const captureIntervalMs = Math.max(1, Math.round(1000 / desiredFPS));

        const targetWidth = sourceConfig.width;
        const targetHeight = sourceConfig.height;
        const jpegQuality = (sourceConfig.jpeg_quality ?? 80) / 100;

        if (!targetWidth || !targetHeight) {
            this.throttledLogAndSend({
                type: 'PerParticipantVideoCaptureManagerMissingTargetDimensions',
                participantId,
                isScreenShare,
                sourceConfig,
            });
            return;
        }

        const { targetCanvas, ctx } = this.createTargetCanvas(targetWidth, targetHeight);
        if (!ctx) {
            this.throttledLogAndSend({
                type: 'PerParticipantVideoCaptureManagerNoCanvasContext',
                participantId,
                isScreenShare,
            });
            return;
        }

        const capture = {
            participantId,
            isScreenShare,
            videoPlayer,
            targetCanvas,
            ctx,
            captureIntervalId: null,
            inFlight: false,
        };

        const captureFrame = async () => {
            if (capture.inFlight) return;

            try {
                if (!window.ws?.mediaSendingEnabled) return;

                // Do not remove the capture from here. The next scan owns cleanup.
                if (!capture.videoPlayer?.isConnected) return;
                if (this.activeCaptures.get(captureKey) !== capture) return;

                const { sourceCanvas, sourceVideo } = this.getSourceElements(capture.videoPlayer);
                if (!sourceCanvas && !sourceVideo) return;

                capture.inFlight = true;

                const didDraw = await this.drawVideoPlayerFrameLetterboxed({
                    videoPlayer: capture.videoPlayer,
                    isScreenShare: capture.isScreenShare,
                    sourceCanvas,
                    sourceVideo,
                    ctx,
                    targetWidth,
                    targetHeight,
                });

                if (!didDraw) return;

                const base64 = targetCanvas.toDataURL('image/jpeg', jpegQuality).split(',', 2)[1];
                if (!base64) return;

                window.ws?.sendPerParticipantVideo?.(
                    capture.participantId,
                    capture.isScreenShare,
                    base64
                );
            } catch (err) {
                this.throttledLogAndSend({
                    type: 'PerParticipantVideoCaptureManagerCaptureFrameError',
                    participantId: capture.participantId,
                    isScreenShare: capture.isScreenShare,
                    error: err.message,
                });
            } finally {
                capture.inFlight = false;
            }
        };

        capture.captureIntervalId = setInterval(captureFrame, captureIntervalMs);
        this.activeCaptures.set(captureKey, capture);

        this.throttledLogAndSend({
            type: sourceType === 'canvas'
                ? 'PerParticipantVideoCaptureManagerStartCanvasElementCapture'
                : 'PerParticipantVideoCaptureManagerStartVideoElementCapture',
            captureKey,
            participantId,
            isScreenShare,
            sourceType,
            targetWidth,
            targetHeight,
            desiredFPS,
        });

        captureFrame();
    }

    stopCapture(captureKey) {
        const capture = this.activeCaptures.get(captureKey);
        if (!capture) return;

        if (capture.captureIntervalId) {
            clearInterval(capture.captureIntervalId);
            capture.captureIntervalId = null;
        }

        this.activeCaptures.delete(captureKey);

        this.throttledLogAndSend({
            type: 'PerParticipantVideoCaptureManagerStopCapture',
            captureKey,
            participantId: capture.participantId,
            isScreenShare: capture.isScreenShare,
        });
    }
}

class ParticipantSpeechStartStopManager {
    constructor() {
        // Only one active speaker at a time
        this.activeSpeaker = null;
    }

    sendSpeechStartStopEvent(participantId, isSpeechStart, timestamp) {
        window.ws?.sendJson({
            type: 'ParticipantSpeechStartStopEvent',
            participantId: participantId.toString(),
            isSpeechStart: isSpeechStart,
            timestamp: timestamp
        });
    }

    addActiveSpeaker(speakerId) {
        if (this.activeSpeaker === speakerId) {
            return;
        }
        if (this.activeSpeaker) {
            this.sendSpeechStartStopEvent(this.activeSpeaker, false, Date.now());
        }
        this.activeSpeaker = speakerId;
        this.sendSpeechStartStopEvent(this.activeSpeaker, true, Date.now());
    }
}

class DominantSpeakerManager {
    constructor() {
        this.dominantSpeakerStreamId = null;
        this.captionAudioTimes = [];
    }

    getLastSpeakerIdForTimestampMs(timestampMs) {
        // Find the caption audio times that are before timestampMs
        const captionAudioTimesBeforeTimestampMs = this.captionAudioTimes.filter(captionAudioTime => captionAudioTime.timestampMs <= timestampMs);
        if (captionAudioTimesBeforeTimestampMs.length === 0) {
            return null;
        }
        // Return the caption audio time with the highest timestampMs
        return captionAudioTimesBeforeTimestampMs.reduce((max, captionAudioTime) => captionAudioTime.timestampMs > max.timestampMs ? captionAudioTime : max).speakerId;
    }

    addCaptionAudioTime(timestampMs, speakerId) {
        this.captionAudioTimes.push({
            timestampMs: timestampMs,
            speakerId: speakerId
        });
    }

    setDominantSpeakerStreamId(dominantSpeakerStreamId) {
        this.dominantSpeakerStreamId = dominantSpeakerStreamId.toString();
    }

    getDominantSpeaker() {
        return virtualStreamToPhysicalStreamMappingManager.virtualStreamIdToParticipant(this.dominantSpeakerStreamId);
    }
}

const handleAudioTrack = async (event) => {
    let lastAudioFormat = null;  // Track last seen format
    
    try {
      // Create processor to get raw frames
      const processor = new MediaStreamTrackProcessor({ track: event.track });
      const generator = new MediaStreamTrackGenerator({ kind: 'audio' });
      
      // Get readable stream of audio frames
      const readable = processor.readable;
      const writable = generator.writable;
  
      const firstStreamId = event.streams[0]?.id;
      if (!firstStreamId) {
        window.ws?.sendJson({
            type: 'AudioTrackError',
            message: 'No stream ID found for audio track'
        });
        return;
      }
      var userIdForStreamId = null;
      var numAttemptsToMapToUserId = 0;
      
        
      // Transform stream to intercept frames
      const transformStream = new TransformStream({
          async transform(frame, controller) {
              if (!frame) {
                  return;
              }
  
              try {
                  // Check if controller is still active
                  if (controller.desiredSize === null) {
                      frame.close();
                      return;
                  }
  
                  // Copy the audio data
                  const numChannels = frame.numberOfChannels;
                  const numSamples = frame.numberOfFrames;
                  const audioData = new Float32Array(numSamples);
                  
                  // Copy data from each channel
                  // If multi-channel, average all channels together
                  if (numChannels > 1) {
                      // Temporary buffer to hold each channel's data
                      const channelData = new Float32Array(numSamples);
                      
                      // Sum all channels
                      for (let channel = 0; channel < numChannels; channel++) {
                          frame.copyTo(channelData, { planeIndex: channel });
                          for (let i = 0; i < numSamples; i++) {
                              audioData[i] += channelData[i];
                          }
                      }
                      
                      // Average by dividing by number of channels
                      for (let i = 0; i < numSamples; i++) {
                          audioData[i] /= numChannels;
                      }
                  } else {
                      // If already mono, just copy the data
                      frame.copyTo(audioData, { planeIndex: 0 });
                  }
  
                  // console.log('frame', frame)
                  // console.log('audioData', audioData)
  
                  // Check if audio format has changed
                  const currentFormat = {
                      numberOfChannels: 1,
                      originalNumberOfChannels: frame.numberOfChannels,
                      numberOfFrames: frame.numberOfFrames,
                      sampleRate: frame.sampleRate,
                      format: frame.format,
                      duration: frame.duration
                  };
  
                  // If format is different from last seen format, send update
                  if (!lastAudioFormat || 
                      JSON.stringify(currentFormat) !== JSON.stringify(lastAudioFormat)) {
                      lastAudioFormat = currentFormat;
                      ws.sendJson({
                          type: 'AudioFormatUpdate',
                          format: currentFormat
                      });
                  }
  
                  // If the audioData buffer is all zeros, then we don't want to send it
                  if (audioData.every(value => value === 0)) {
                      return;
                  }
  
                  if (!userIdForStreamId) {
                    userIdForStreamId = window.userManager?.getUserIdFromStreamId(firstStreamId);
                    if (userIdForStreamId) {
                        window.ws?.sendJson({
                                type: 'AudioTrackMappedToUserId',
                                trackId: event.track.id,
                                streamId: firstStreamId,
                                userId: userIdForStreamId
                        });
                    }
                    numAttemptsToMapToUserId++;
                    if (numAttemptsToMapToUserId === 1000 && !userIdForStreamId) {
                        window.ws?.sendJson({
                            type: 'AudioTrackMappedToUserIdTimedOut',
                            trackId: event.track.id,
                            streamId: firstStreamId,
                        });
                    }
                  }
                  if (userIdForStreamId)
                    ws.sendPerParticipantAudio(userIdForStreamId, audioData);
                      
                  // Pass through the original frame
                  controller.enqueue(frame);
              } catch (error) {
                  console.error('Error processing frame:', error);
                  frame.close();
              }
          },
          flush() {
              console.log('Transform stream flush called');
          }
      });
  
      // Create an abort controller for cleanup
      const abortController = new AbortController();
  
      try {
          // Connect the streams
          await readable
              .pipeThrough(transformStream)
              .pipeTo(writable, {
                  signal: abortController.signal
              })
              .catch(error => {
                  if (error.name !== 'AbortError') {
                      console.error('Pipeline error:', error);
                  }
              });
      } catch (error) {
          console.error('Stream pipeline error:', error);
          abortController.abort();
      }
  
    } catch (error) {
        console.error('Error setting up audio interceptor:', error);
    }
  };
  

class RTCInterceptor {
    constructor(callbacks) {
        // Store the original RTCPeerConnection
        const originalRTCPeerConnection = window.RTCPeerConnection;
        
        // Store callbacks
        const onPeerConnectionCreate = callbacks.onPeerConnectionCreate || (() => {});
        const onDataChannelCreate = callbacks.onDataChannelCreate || (() => {});
        
        // Override the RTCPeerConnection constructor
        window.RTCPeerConnection = function(...args) {
            // Create instance using the original constructor
            const peerConnection = Reflect.construct(
                originalRTCPeerConnection, 
                args
            );
            
            // Notify about the creation
            onPeerConnectionCreate(peerConnection);
            
            // Override createDataChannel
            const originalCreateDataChannel = peerConnection.createDataChannel.bind(peerConnection);
            peerConnection.createDataChannel = (label, options) => {
                const dataChannel = originalCreateDataChannel(label, options);
                onDataChannelCreate(dataChannel, peerConnection);
                return dataChannel;
            };
            
            return peerConnection;
        };

        window.RTCPeerConnection.prototype.addTransceiver = originalRTCPeerConnection.prototype.addTransceiver;
        window.RTCPeerConnection.prototype.addTrack = originalRTCPeerConnection.prototype.addTrack;
    }
}

new RTCInterceptor({
    onPeerConnectionCreate: (peerConnection) => {
        console.log('New RTCPeerConnection created:', peerConnection);

        peerConnection.addEventListener('track', (event) => {
            console.log('New track:', {
                trackId: event.track.id,
                trackKind: event.track.kind,
                streams: event.streams,
            });

            window.ws?.sendJson({
                type: 'WebRTCTrackStarted',
                trackId: event.track.id,
                trackKind: event.track.kind,
                streams: event.streams?.map(stream => stream?.id),
            });

            // We need to capture every audio track in the meeting,
            // but we don't need to do anything with the video tracks
            if (event.track.kind === 'audio') {
                window.mixedAudioStreamManager?.addAudioTrackFromTrackEvent(event);
                if (window.initialData.sendPerParticipantAudio) {
                    handleAudioTrack(event);
                }
            }
        });
    },
});

class MixedAudioStreamManager {
    constructor() {
        this.audioTracks = [];
        this.meetingAudioStream = null;
        this.audioTracksToBeAdded = [];
        this.audioContext = null;
        this.destination = null;
        this.seenTrackIds = new Set();
        this.mixedAudioTrack = null;
    }


    addAudioStream(audioStream) {
        const track = audioStream.getAudioTracks()[0];
        if (track) {
            this.addAudioTrack(track);
        }
    }

    addAudioTrackFromTrackEvent(trackEvent) {
        if (!trackEvent.track)
            return;
        const firstStreamId = trackEvent.streams[0]?.id;
        // streamId must contain +CS+ in it, which means it's from Zoom, not from a voice agent.
        if (!firstStreamId?.includes('+CS+')) {
            window.ws?.sendJson({
                type: 'AudioTrackNotAddedToMeetingAudioStream',
                trackId: trackEvent.track.id,
                streams: trackEvent.streams?.map(stream => stream?.id),
            });
            return;
        }
        window.ws?.sendJson({
            type: 'AudioTrackAddedToMeetingAudioStream',
            trackId: trackEvent.track.id,
            streams: trackEvent.streams?.map(stream => stream?.id),
        });
        this.addAudioTrack(trackEvent.track);
    }

    addAudioTrack(track) {
        if (!track || this.seenTrackIds.has(track.id)) {
            return;
        }

        // If start() already ran, patch the new track into the existing mix.
        if (this.audioContext && this.destination) {
            const mediaStream = new MediaStream([track]);
            const source = this.audioContext.createMediaStreamSource(mediaStream);
            source.connect(this.destination);
            this.seenTrackIds.add(track.id);
        }
        else {
            this.audioTracksToBeAdded.push(track);
        }
    }

    createStream() {
        if (this.meetingAudioStream)
            return;
        this.audioContext = new AudioContext({ sampleRate: 48000 });
        this.destination = this.audioContext.createMediaStreamDestination();

        this.audioTracksToBeAdded.forEach(track => this.addAudioTrack(track));

        this.meetingAudioStream = this.destination.stream;

        // Create a source from the destination's stream so that it actually plays
        this.audioContext.createMediaStreamSource(this.destination.stream);

        this.mixedAudioTrack = this.destination.stream.getAudioTracks()[0];

        // Process and send mixed audio if enabled
        if (window.initialData.sendMixedAudio && this.mixedAudioTrack) {
            this.processMixedAudioTrack();
        }

        window.ws?.sendJson({
            type: 'MeetingAudioStreamCreated',
            message: 'Meeting audio stream created',
        });
    }

    getMeetingAudioStream() {
        this.createStream();
        return this.meetingAudioStream;
    }

    async processMixedAudioTrack() {
        try {
            // Create processor to get raw audio frames from the mixed audio track
            const processor = new MediaStreamTrackProcessor({ track: this.mixedAudioTrack });
            const generator = new MediaStreamTrackGenerator({ kind: 'audio' });

            // Get readable stream of audio frames
            const readable = processor.readable;
            const writable = generator.writable;

            // Transform stream to intercept and send audio frames
            const transformStream = new TransformStream({
                async transform(frame, controller) {
                    if (!frame) {
                        return;
                    }

                    try {
                        // Check if controller is still active
                        if (controller.desiredSize === null) {
                            frame.close();
                            return;
                        }

                        // Copy the audio data
                        const numChannels = frame.numberOfChannels;
                        const numSamples = frame.numberOfFrames;
                        const audioData = new Float32Array(numSamples);

                        // Copy data from each channel
                        // If multi-channel, average all channels together to create mono output
                        if (numChannels > 1) {
                            // Temporary buffer to hold each channel's data
                            const channelData = new Float32Array(numSamples);

                            // Sum all channels
                            for (let channel = 0; channel < numChannels; channel++) {
                                frame.copyTo(channelData, { planeIndex: channel });
                                for (let i = 0; i < numSamples; i++) {
                                    audioData[i] += channelData[i];
                                }
                            }

                            // Average by dividing by number of channels
                            for (let i = 0; i < numSamples; i++) {
                                audioData[i] /= numChannels;
                            }
                        } else {
                            // If already mono, just copy the data
                            frame.copyTo(audioData, { planeIndex: 0 });
                        }

                        // Send mixed audio data via websocket
                        const timestamp = performance.now();
                        window.ws.sendMixedAudio(timestamp, audioData);

                        // Pass through the original frame
                        controller.enqueue(frame);
                    } catch (error) {
                        console.error('Error processing mixed audio frame:', error);
                        frame.close();
                    }
                },
                flush() {
                    console.log('Mixed audio transform stream flush called');
                }
            });

            // Create an abort controller for cleanup
            const abortController = new AbortController();

            try {
                // Connect the streams
                await readable
                    .pipeThrough(transformStream)
                    .pipeTo(writable, {
                        signal: abortController.signal
                    })
                    .catch(error => {
                        if (error.name !== 'AbortError') {
                            console.error('Mixed audio pipeline error:', error);
                        }
                    });
            } catch (error) {
                console.error('Mixed audio stream pipeline error:', error);
                abortController.abort();
            }

        } catch (error) {
            console.error('Error setting up mixed audio processor:', error);
        }
    }
}

// Style manager
class StyleManager {
    constructor() {
        this.started = false;
    }

    async start() {
        console.log('StyleManager start');

        this.started = true;

        if (window.zoomInitialData.modifyDomForVideoRecording) {
            this.onlyShowSubsetofZoomUI();
        }

        if (initialData.sendPerParticipantVideo) {
            window.perParticipantVideoCaptureManager.start();
        }

        // If we have a room sync source participant, then start streaming its
        // media into the meeting.
        if (window.initialData.roomSyncSourceParticipantConfiguration && window.streamRoomSyncSourceParticipant) {
            window.streamRoomSyncSourceParticipant().catch((error) => {
                console.error('Failed to stream room sync source participant:', error);
                window.ws?.sendJson({
                    type: 'Error',
                    message: 'Failed to stream room sync source participant: ' + error.message
                });
            });
        }

        // Ensure the mixed meeting audio stream is set up so that mixed audio can
        // be processed and sent over the websocket when enabled.
        if (initialData.sendMixedAudio) {
            window.mixedAudioStreamManager?.getMeetingAudioStream();
        }
    }
    
    getMeetingAudioStream() {
        if (!this.started)
            return null;
        return window.mixedAudioStreamManager?.getMeetingAudioStream();
    }

    async stop() {
        console.log('StyleManager stop');
        if (window.zoomInitialData.modifyDomForVideoRecording) {
            this.showAllOfZoomUI();
        }
    }

    onlyShowSubsetofZoomUI() {
        try {
            // Inject a style element that hides any ReactModal content
            if (!document.getElementById('attendee-custom-style')) {
                const styleElement = document.createElement('style');
                styleElement.id = 'attendee-custom-style';
                styleElement.textContent = '.ReactModal__Content { display: none !important; } #notificationManager { display: none !important; }';
                document.head.appendChild(styleElement);
            }

            // Find the main element that contains all the video elements
            this.mainElement = document.querySelector('#video-pip-container');
            if (!this.mainElement) {
                console.error('No #video-pip-container element found in the DOM');
                window.ws.sendJson({
                    type: 'Error',
                    message: 'No #video-pip-container element found in the DOM'
                });
                return;
            }

            const ancestors = [];
            let parent = this.mainElement.parentElement;
            while (parent) {
                ancestors.push(parent);
                parent = parent.parentElement;
            }
            
            // Hide all elements except main, its ancestors, and its descendants
            document.querySelectorAll('body *').forEach(element => {
                if (element !== this.mainElement && 
                    !ancestors.includes(element) && 
                    !this.mainElement.contains(element)) {
                    element.style.display = 'none';
                }
            });
        } catch (error) {
            console.error('Error in onlyShowSubsetofZoomUI:', error);
            window.ws.sendJson({
                type: 'Error',
                message: 'Error in onlyShowSubsetofZoomUI: ' + error.message
            });
        }
    }


    showAllOfZoomUI() {
        // Remove the injected style element that hid the ReactModal content
        const styleElement = document.getElementById('attendee-custom-style');
        if (styleElement) {
            styleElement.remove();
        }

        // Restore all elements that were hidden by onlyShowSubsetofZoomUI
        document.querySelectorAll('body *').forEach(element => {
            if (element.style.display === 'none') {
                // Only reset display property if we set it to 'none'
                // We can check if the element is a direct child of body or not in main/ancestors
                const isInMainTree = this.mainElement && 
                    (this.mainElement === element || 
                     this.mainElement.contains(element) || 
                     element.contains(this.mainElement));
                
                if (!isInMainTree) {
                    // Reset the display property to its default or empty string
                    // This will restore the element's original display value
                    element.style.display = '';
                }
            }
        });
        
        console.log('Restored all hidden elements to their original display values');
    }
}

// Websocket client
class WebSocketClient {
    // Message types
    static MESSAGE_TYPES = {
        JSON: 1,
        VIDEO: 2,
        AUDIO: 3,
        ENCODED_MP4_CHUNK: 4,
        PER_PARTICIPANT_AUDIO: 5,
        PER_PARTICIPANT_VIDEO: 6,
    };

    constructor() {
        const url = `ws://localhost:${window.initialData.websocketPort}`;
        console.log('WebSocketClient url', url);
        this.ws = new WebSocket(url);
        this.ws.binaryType = 'arraybuffer';
        
        this.ws.onopen = () => {
            console.log('WebSocket Connected');
        };
        
        this.ws.onmessage = (event) => {
            this.handleMessage(event.data);
        };
        
        this.ws.onerror = (error) => {
            console.error('WebSocket Error:', error);
        };
        
        this.ws.onclose = () => {
            console.log('WebSocket Disconnected');
        };

        this.mediaSendingEnabled = false;
    }

    async enableMediaSending() {
        this.mediaSendingEnabled = true;
        await window.styleManager.start();
    }

    async disableMediaSending() {
        window.styleManager.stop();
        // Give the media recorder a bit of time to send the final data
        await new Promise(resolve => setTimeout(resolve, 2000));
        this.mediaSendingEnabled = false;
    }

    handleMessage(data) {
        const view = new DataView(data);
        const messageType = view.getInt32(0, true); // true for little-endian
        
        // Handle different message types
        switch (messageType) {
            case WebSocketClient.MESSAGE_TYPES.JSON:
                const jsonData = new TextDecoder().decode(new Uint8Array(data, 4));
                console.log('Received JSON message:', JSON.parse(jsonData));
                break;
            // Add future message type handlers here
            default:
                console.warn('Unknown message type:', messageType);
        }
    }

    sendJson(data) {
        if (this.ws.readyState !== WebSocket.OPEN) {
            console.error('WebSocket is not connected');
            return;
        }

        try {
            // Convert JSON to string then to Uint8Array
            const jsonString = JSON.stringify(data);
            const jsonBytes = new TextEncoder().encode(jsonString);
            
            // Create final message: type (4 bytes) + json data
            const message = new Uint8Array(4 + jsonBytes.length);
            
            // Set message type (1 for JSON)
            new DataView(message.buffer).setInt32(0, WebSocketClient.MESSAGE_TYPES.JSON, true);
            
            // Copy JSON data after type
            message.set(jsonBytes, 4);
            
            // Send the binary message
            this.ws.send(message.buffer);
        } catch (error) {
            console.error('Error sending WebSocket message:', error);
            console.error('Message data:', data);
        }
    }

    sendClosedCaptionUpdate(item) {
        if (!this.mediaSendingEnabled)
            return;

        this.sendJson({
            type: 'CaptionUpdate',
            caption: item
        });
    }

    sendPerParticipantAudio(participantId, audioData) {
        if (this.ws.readyState !== WebSocket.OPEN) {
        console.error('WebSocket is not connected for per participant audio send', this.ws.readyState);
        return;
        }

        if (!this.mediaSendingEnabled) {
        return;
        }

        try {
            // Convert participantId to UTF-8 bytes
            const participantIdBytes = new TextEncoder().encode(participantId);
            
            // Create final message: type (4 bytes) + participantId length (1 byte) + 
            // participantId bytes + audio data
            const message = new Uint8Array(4 + 1 + participantIdBytes.length + audioData.buffer.byteLength);
            const dataView = new DataView(message.buffer);
            
            // Set message type (5 for PER_PARTICIPANT_AUDIO)
            dataView.setInt32(0, WebSocketClient.MESSAGE_TYPES.PER_PARTICIPANT_AUDIO, true);
            
            // Set participantId length as uint8 (1 byte)
            dataView.setUint8(4, participantIdBytes.length);
            
            // Copy participantId bytes
            message.set(participantIdBytes, 5);
            
            // Copy audio data after type, length and participantId
            message.set(new Uint8Array(audioData.buffer), 5 + participantIdBytes.length);
            
            // Send the binary message
            this.ws.send(message.buffer);
        } catch (error) {
            console.error('Error sending WebSocket audio message:', error);
        }
    }

    sendPerParticipantVideo(participantId, isScreenShare, videoData) {
        if (this.ws.readyState !== WebSocket.OPEN) {
          console.error('WebSocket is not connected for per participant video send', this.ws.readyState);
          return;
        }
    
        if (!this.mediaSendingEnabled) {
          return;
        }
    
        try {
            // Convert participantId to UTF-8 bytes
            const participantIdBytes = new TextEncoder().encode(participantId);
            
            // Convert videoData string to UTF-8 bytes
            const videoDataBytes = new TextEncoder().encode(videoData);
            
            // Create final message: type (4 bytes) + participantId length (1 byte) + 
            // participantId bytes + isScreenShare (1 byte) + video data
            const message = new Uint8Array(4 + 1 + participantIdBytes.length + 1 + videoDataBytes.length);
            const dataView = new DataView(message.buffer);
            
            // Set message type (6 for PER_PARTICIPANT_VIDEO)
            dataView.setInt32(0, WebSocketClient.MESSAGE_TYPES.PER_PARTICIPANT_VIDEO, true);
            
            // Set participantId length as uint8 (1 byte)
            dataView.setUint8(4, participantIdBytes.length);
            
            // Copy participantId bytes
            message.set(participantIdBytes, 5);
            
            // Set isScreenShare byte (0 = webcam, 1 = screenshare)
            dataView.setUint8(5 + participantIdBytes.length, isScreenShare ? 1 : 0);
            
            // Copy video data after type, length, participantId, and isScreenShare
            message.set(videoDataBytes, 5 + participantIdBytes.length + 1);
            
            // Send the binary message
            this.ws.send(message.buffer);
        } catch (error) {
            console.error('Error sending WebSocket video message:', error);
        }
      }
  

    sendMixedAudio(timestamp, audioData) {
        if (this.ws.readyState !== WebSocket.OPEN) {
            console.error('WebSocket is not connected for audio send', this.ws.readyState);
            return;
        }

        if (!this.mediaSendingEnabled) {
            return;
        }

        try {
            // Create final message: type (4 bytes) + audio data
            const message = new Uint8Array(4 + audioData.buffer.byteLength);
            const dataView = new DataView(message.buffer);
            
            // Set message type (3 for AUDIO)
            dataView.setInt32(0, WebSocketClient.MESSAGE_TYPES.AUDIO, true);
            
            // Copy audio data after type
            message.set(new Uint8Array(audioData.buffer), 4);
            
            // Send the binary message
            this.ws.send(message.buffer);
        } catch (error) {
            console.error('Error sending WebSocket audio message:', error);
        }
    }
}

class UserManager {
    constructor(ws) {
        this.allUsersMap = new Map();
        this.currentUsersMap = new Map();
        this.deviceOutputMap = new Map();
        this.activeScreenSharerDeviceIds = new Set();

        this.ws = ws;
    }

    getUserIdFromStreamId(streamId) {
        const decoded = decodeURIComponent(streamId);
        const match = decoded.match(/^(\d+)\+/);
        if (match) {
            const rawId = Number(match[1]);
            const participantId = rawId >> 10 << 10;
            // Check if this exists in the current users map
            if (this.currentUsersMap.has(participantId.toString())) {
                return participantId.toString();
            }
            return null;
        }
        return null;
    }

    getUserByDeviceId(deviceId) {
        return this.allUsersMap.get(deviceId);
    }

    // constants for meeting status
    MEETING_STATUS = {
        IN_MEETING: 1,
        NOT_IN_MEETING: 6
    }

    getCurrentUsersInMeeting() {
        return Array.from(this.currentUsersMap.values()).filter(user => user.status === this.MEETING_STATUS.IN_MEETING);
    }

    getCurrentUsersInMeetingWhoAreScreenSharing() {
        return this.getCurrentUsersInMeeting().filter(user => user.parentDeviceId);
    }

    convertUser(zoomUser) {
        return {
            deviceId: zoomUser.userId.toString(),
            displayName: zoomUser.userName,
            fullName: zoomUser.userName,
            profile: '',
            status: zoomUser.state,
            isHost: zoomUser.isHost,
            humanized_status: zoomUser.state === "active" ? "in_meeting" : "not_in_meeting",
            isCurrentUser: zoomUser.self,
            deviceUserId: this.getDeviceUserId(zoomUser)
        };
    }

    // The SDK's user events don't include the user's strConfUserID, so look it up in the attendee list in redux.
    // Keep the one we have if it isn't there, since a user who left is no longer in the list.
    getDeviceUserId(zoomUser) {
        const deviceId = zoomUser.userId.toString();
        let attendee = null;
        try {
            const attendees = window.__reduxStore?.getState()?.attendeesList?.attendeesList;
            attendee = Array.isArray(attendees) ? attendees.find(candidate => candidate.userId?.toString() === deviceId) : null;
        } catch (e) {
            this.deviceUserIdLookupErrorCount = (this.deviceUserIdLookupErrorCount || 0) + 1;
            if (this.deviceUserIdLookupErrorCount % 100 === 1) {
                this.ws.sendJson({ type: 'DeviceUserIdLookupError', error: e.message, count: this.deviceUserIdLookupErrorCount });
            }
        }
        return attendee?.strConfUserID || this.allUsersMap.get(deviceId)?.deviceUserId || null;
    }

    detectScreenShareChange(zoomUser) {
      const deviceId = zoomUser.userId.toString();
      const wasSharing = this.activeScreenSharerDeviceIds.has(deviceId);
      // Some events (e.g. onUserJoin) may not include sharingStatus, in which case we keep the previous value
      const isSharing = zoomUser.state === 'active' && (zoomUser.sharingStatus === undefined ? wasSharing : zoomUser.sharingStatus !== 'stopped');
      if (isSharing === wasSharing) {
        return;
      }
      if (isSharing) {
        this.activeScreenSharerDeviceIds.add(deviceId);
      } else {
        this.activeScreenSharerDeviceIds.delete(deviceId);
      }
      this.ws.sendJson({
        type: 'ScreenshareStartStopEvent',
        participantId: deviceId,
        isScreenshareStart: isSharing,
        timestamp: Date.now()
      });
    }

    // The SDK fires its user events while a redux reducer is running, when the store can't be read
    // (getState throws), so handle them once the dispatch has finished. Timers run in order, so events stay in order.
    singleUserSynced(user) {
      setTimeout(() => this.handleSingleUserSynced(user), 0);
    }

    handleSingleUserSynced(user) {
      const convertedUser = this.convertUser(user);
      console.log('singleUserSynced called w', convertedUser);
      // Create array with new user and existing users, then filter for unique deviceIds
      // keeping the first occurrence (new user takes precedence)
      const allUsers = [...this.currentUsersMap.values(), convertedUser];
      console.log('allUsers', allUsers);
      const uniqueUsers = Array.from(
        new Map(allUsers.map(singleUser => [singleUser.deviceId, singleUser])).values()
      );
      this.newUsersListSynced(uniqueUsers);
      this.detectScreenShareChange(user);
    }

    newUsersListSynced(newUsersList) {
        console.log('newUsersListSynced called w', newUsersList);
        // Get the current user IDs before updating
        const previousUserIds = new Set(this.currentUsersMap.keys());
        const newUserIds = new Set(newUsersList.map(user => user.deviceId));
        const updatedUserIds = new Set([])

        // Update all users map
        for (const user of newUsersList) {
            if (previousUserIds.has(user.deviceId) && JSON.stringify(this.currentUsersMap.get(user.deviceId)) !== JSON.stringify(user)) {
                updatedUserIds.add(user.deviceId);
            }

            this.allUsersMap.set(user.deviceId, {
                deviceId: user.deviceId,
                displayName: user.displayName,
                fullName: user.fullName,
                profile: user.profile,
                status: user.status,
                humanized_status: user.humanized_status,
                parentDeviceId: user.parentDeviceId,
                isCurrentUser: user.isCurrentUser,
                isHost: user.isHost,
                deviceUserId: user.deviceUserId
            });
        }

        // Calculate new, removed, and updated users
        const newUsers = newUsersList.filter(user => !previousUserIds.has(user.deviceId));
        const removedUsers = Array.from(previousUserIds)
            .filter(id => !newUserIds.has(id))
            .map(id => this.currentUsersMap.get(id));

        if (removedUsers.length > 0) {
            console.log('removedUsers', removedUsers);
        }

        // Clear current users map and update with new list
        this.currentUsersMap.clear();
        for (const user of newUsersList) {
            this.currentUsersMap.set(user.deviceId, {
                deviceId: user.deviceId,
                displayName: user.displayName,
                fullName: user.fullName,
                profilePicture: user.profilePicture,
                status: user.status,
                humanized_status: user.humanized_status,
                parentDeviceId: user.parentDeviceId,
                isCurrentUser: user.isCurrentUser,
                isHost: user.isHost,
                deviceUserId: user.deviceUserId
            });
        }

        const updatedUsers = Array.from(updatedUserIds).map(id => this.currentUsersMap.get(id));

        if (newUsers.length > 0 || removedUsers.length > 0 || updatedUsers.length > 0) {
            this.ws.sendJson({
                type: 'UsersUpdate',
                newUsers: newUsers,
                removedUsers: removedUsers,
                updatedUsers: updatedUsers
            });
        }
    }
}

// This code intercepts the connect method on the AudioNode class
// When something is connected to the speaker the underlying track is added to our styleManager
// so that it can be aggregated into a stream representing the meeting audio
(() => {
    const origConnect = AudioNode.prototype.connect;
  
    AudioNode.prototype.connect = function(target, ...rest) {

      // Only intercept connections directly to the speakers. The target !== window.botOutputManager?.getAudioContextDestination() condition is to avoid capturing the bots output 
      if (target instanceof AudioDestinationNode && target !== window.botOutputManager?.getAudioContextDestination()) {
        const ctx = this.context;
        // Create a single tee per context
        if (!ctx.__captureTee) {
        try{
          const tee = ctx.createGain();
          const tap = ctx.createMediaStreamDestination();
          origConnect.call(tee, ctx.destination); // keep normal playback
          origConnect.call(tee, tap);             // capture
          ctx.__captureTee = { tee, tap };
          const capturedStream = tap.stream;
          if (capturedStream)
            window.mixedAudioStreamManager.addAudioStream(capturedStream);
        }
        catch (error) {
            console.error('Error in AudioNodeInterceptor:', error);
        }
        }
  
        // Reroute to the tee instead of the destination
        return origConnect.call(this, ctx.__captureTee.tee, ...rest);
      }
  
      return origConnect.call(this, target, ...rest);
    };
  })();

const ws = new WebSocketClient();
window.ws = ws;
const dominantSpeakerManager = new DominantSpeakerManager();
window.dominantSpeakerManager = dominantSpeakerManager;
const styleManager = new StyleManager();
window.styleManager = styleManager;
const userManager = new UserManager(ws);
window.userManager = userManager;
const participantSpeechStartStopManager = new ParticipantSpeechStartStopManager();
window.participantSpeechStartStopManager = participantSpeechStartStopManager;
const mixedAudioStreamManager = new MixedAudioStreamManager();
window.mixedAudioStreamManager = mixedAudioStreamManager;
const perParticipantVideoCaptureManager = new PerParticipantVideoCaptureManager();
window.perParticipantVideoCaptureManager = perParticipantVideoCaptureManager;

// Called by the bot when it receives a PerParticipantVideoSnapshotRequest. The frames are
// sent back over the websocket in a PerParticipantVideoSnapshotResult message.
window.capturePerParticipantVideoSnapshot = async (requestId, videoConfig) => {
    try {
        if (!window.ws?.mediaSendingEnabled) {
            throw new Error('Bot is not recording');
        }

        const frames = await window.perParticipantVideoCaptureManager.captureSnapshot(videoConfig);
        window.ws?.sendJson({
            type: 'PerParticipantVideoSnapshotResult',
            requestId,
            frames,
        });
    } catch (err) {
        console.error('Error capturing per participant video snapshot', err);
        window.ws?.sendJson({
            type: 'PerParticipantVideoSnapshotResult',
            requestId,
            frames: [],
            error: err.message || 'Unknown error',
        });
    }
};

const turnOnCameraArialLabel = "start my video"
const turnOffCameraArialLabel = "stop my video"
const turnOnMicArialLabel = "unmute my microphone"
const turnOffMicArialLabel = "mute my microphone"
const turnOnScreenshareArialLabel = "Share Screen"
const turnOffScreenshareClass = "sharer-button--stop"

function findCameraButton(ariaLabel) {
    return document.querySelector(`button[aria-label="${ariaLabel}"]`) || document.querySelector(`div[aria-label="${ariaLabel}"]`);
}

let cameraShouldBeOn = false;
let cameraUpdateQueue = Promise.resolve();

function setCamera(shouldBeOn) {
    cameraShouldBeOn = shouldBeOn;
    // One at a time, so that two updates don't both click the button
    cameraUpdateQueue = cameraUpdateQueue.then(updateCamera).catch(error => {
        window.ws?.sendJson({ type: 'Error', message: 'Error in updateCamera: ' + error.message });
    });
    return cameraUpdateQueue;
}

// Clicks the camera button until the camera is in the state that was asked for last
async function updateCamera() {
    // The button only shows the new state a moment after it is clicked, so its label is ignored until it changes
    let clickedLabel = null;
    const numAttempts = 30;
    for (let i = 0; i < numAttempts; i++) {
        const label = [turnOnCameraArialLabel, turnOffCameraArialLabel].find(findCameraButton);
        if (label && label !== clickedLabel) {
            const cameraIsOn = label === turnOffCameraArialLabel;
            if (cameraIsOn === cameraShouldBeOn) {
                return;
            }
            console.log(`Clicking the camera button to turn it ${cameraShouldBeOn ? "on" : "off"}`);
            findCameraButton(label).click();
            clickedLabel = label;
            i = 0;
        }
        await new Promise(resolve => setTimeout(resolve, 100));
    }
    window.ws?.sendJson({
        type: 'Error',
        message: clickedLabel ? `Camera button still says "${clickedLabel}" after clicking it` : 'Camera button not found in updateCamera'
    });
}

function turnOnCamera() {
    window.attendeeTurnOnCameraWasCalled = true;
    return setCamera(true);
}

function turnOffCamera() {
    return setCamera(false);
}

let turnOnMicSkippedCount = 0;

function turnOnMic() {
    // Someone else in the meeting muted the bot (see BotMicrophoneWatcher in zoom_web_redux_interceptor.js),
    // so stay muted instead of unmuting for the next audio the bot plays
    if (window.botMicrophoneWatcher?.mutedByOtherParticipant) {
        turnOnMicSkippedCount++;
        if (turnOnMicSkippedCount % 100 === 1) {
            window.ws?.sendJson({ type: 'TurnOnMicSkippedBecauseMutedByOtherParticipant', count: turnOnMicSkippedCount });
        }
        return;
    }
    // Click microphone button to turn it on
    const microphoneButton = document.querySelector(`button[aria-label="${turnOnMicArialLabel}"]`) || document.querySelector(`div[aria-label="${turnOnMicArialLabel}"]`);
    if (microphoneButton) {
        console.log("Clicking the microphone button to turn it on");
        microphoneButton.click();
    } else {
        console.log("Microphone button not found");
    }
}

function turnOffMic() {
    // Click microphone button to turn it off
    const microphoneButton = document.querySelector(`button[aria-label="${turnOffMicArialLabel}"]`) || document.querySelector(`div[aria-label="${turnOffMicArialLabel}"]`);
    if (microphoneButton) {
        console.log("Clicking the microphone button to turn it off");
        microphoneButton.click();
    } else {
        console.log("Microphone off button not found");
    }
}

function turnOnMicAndCamera() {
    // Click microphone button to turn it on
    const microphoneButton = document.querySelector(`button[aria-label="${turnOnMicArialLabel}"]`) || document.querySelector(`div[aria-label="${turnOnMicArialLabel}"]`);
    if (microphoneButton) {
        console.log("Clicking the microphone button to turn it on");
        microphoneButton.click();
    } else {
        console.log("Microphone button not found");
    }

    // Click camera button to turn it on
    const cameraButton = document.querySelector(`button[aria-label="${turnOnCameraArialLabel}"]`) || document.querySelector(`div[aria-label="${turnOnCameraArialLabel}"]`);
    if (cameraButton) {
        console.log("Clicking the camera button to turn it on");
        cameraButton.click();
    } else {
        console.log("Camera button not found");
    }
}

function turnOffMicAndCamera() {
    // Click microphone button to turn it off
    const microphoneButton = document.querySelector(`button[aria-label="${turnOffMicArialLabel}"]`) || document.querySelector(`div[aria-label="${turnOffMicArialLabel}"]`);
    if (microphoneButton) {
        console.log("Clicking the microphone button to turn it off");
        microphoneButton.click();
    } else {
        console.log("Microphone off button not found");
    }

    // Click camera button to turn it off
    const cameraButton = document.querySelector(`button[aria-label="${turnOffCameraArialLabel}"]`) || document.querySelector(`div[aria-label="${turnOffCameraArialLabel}"]`);
    if (cameraButton) {
        console.log("Clicking the camera button to turn it off");
        cameraButton.click();
    } else {
        console.log("Camera off button not found");
    }
}

function turnOnMicAndScreenshare() {
    // Click microphone button to turn it on
    const microphoneButton = document.querySelector(`button[aria-label="${turnOnMicArialLabel}"]`) || document.querySelector(`div[aria-label="${turnOnMicArialLabel}"]`);
    if (microphoneButton) {
        console.log("Clicking the microphone button to turn it on");
        microphoneButton.click();
    } else {
        console.log("Microphone button not found");
    }

    // Click screenshare button to turn it on
    const screenshareButton = document.querySelector(`button[aria-label="${turnOnScreenshareArialLabel}"]`) || document.querySelector(`div[aria-label="${turnOnScreenshareArialLabel}"]`);
    if (screenshareButton) {
        console.log("Clicking the screenshare button to turn it on");
        screenshareButton.click();
    } else {
        console.log("Screenshare button not found");
    }
}

function turnOffMicAndScreenshare() {
    // Click microphone button to turn it off
    const microphoneButton = document.querySelector(`button[aria-label="${turnOffMicArialLabel}"]`) || document.querySelector(`div[aria-label="${turnOffMicArialLabel}"]`);
    if (microphoneButton) {
        console.log("Clicking the microphone button to turn it off");
        microphoneButton.click();
    } else {
        console.log("Microphone off button not found");
    }

    // Click screenshare button to turn it off
    const screenshareButton = document.querySelector(`.${turnOffScreenshareClass}`);
    if (screenshareButton) {
        console.log("Clicking the screenshare button to turn it off");
        screenshareButton.click();
    } else {
        console.log("Screenshare off button not found");
    }
}

async function turnOnScreenshare() {
    const findScreenshareButton = () => document.querySelector(`button[aria-label="${turnOnScreenshareArialLabel}"]`) || document.querySelector(`div[aria-label="${turnOnScreenshareArialLabel}"]`);
    let screenshareButton = findScreenshareButton();

    // StyleManager hides the toolbar while recording. Zoom then removes the buttons it thinks don't fit, including this one.
    // Lay the toolbar out again until the button is back, but keep it invisible so that it doesn't show up in the recording.
    const toolbar = document.getElementById('wc-footer');
    const toolbarWasHidden = !screenshareButton && toolbar?.style.display === 'none';
    if (toolbarWasHidden) {
        toolbar.style.opacity = '0';
        toolbar.style.display = '';
        for (let i = 0; i < 50 && !screenshareButton; i++) {
            await new Promise(resolve => setTimeout(resolve, 100));
            screenshareButton = findScreenshareButton();
        }
    }

    // Click screenshare button to turn it on
    if (screenshareButton) {
        console.log("Clicking the screenshare button to turn it on");
        screenshareButton.click();
    } else {
        window.ws?.sendJson({
            type: 'Error',
            message: 'Screenshare button not found in turnOnScreenshare'
        });
    }

    if (toolbarWasHidden) {
        toolbar.style.display = 'none';
        toolbar.style.opacity = '';
    }
}

function turnOffScreenshare() {
    // Click screenshare button to turn it off
    const screenshareButton = document.querySelector(`.${turnOffScreenshareClass}`);
    if (screenshareButton) {
        console.log("Clicking the screenshare button to turn it off");
        screenshareButton.click();
    } else {
        console.log("Screenshare off button not found");
    }
}

// BotOutputManager is defined in shared_chromedriver_payload.js

botOutputManager = new BotOutputManager({
    turnOnWebcam: turnOnCamera,
    turnOffWebcam: turnOffCamera,
    turnOnScreenshare: turnOnScreenshare,
    turnOffScreenshare: turnOffScreenshare,
    turnOnMic: turnOnMic,
    turnOffMic: turnOffMic,
    callOriginalGetUserMedia: true,
});

window.botOutputManager = botOutputManager;
