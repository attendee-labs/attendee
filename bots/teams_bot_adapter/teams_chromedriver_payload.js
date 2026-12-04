(function () {
    const CONV_HOST_REGEX = /(^|\.)(teams\.microsoft\.(com|us)|skype\.com)$/;
    const CONV_PATH_REGEX = /\/conv\/[^/]+\/?$/;

    let installed = false;
    let done = false;

    function isTargetUrl(input) {
      try {
        const raw = typeof input === 'string' ? input : (input instanceof Request ? input.url : String(input));
        const url = new URL(raw, window.location.href);
        return CONV_HOST_REGEX.test(url.hostname) && CONV_PATH_REGEX.test(url.pathname);
      } catch (_) {
        return false;
      }
    }

    // Telemetry must never break the intercepted fetch.
    function safeSendJson(message) {
      try { window.ws?.sendJson(message); } catch (_) {}
    }

    function getMethod(input, init) {
      if (init?.method) return String(init.method).toUpperCase();
      if (input instanceof Request) return input.method.toUpperCase();
      return 'GET';
    }

    // Returns the rewritten body string, or null if the body isn't a conversation join request.
    function rewriteBody(bodyText) {
      let parsed;
      try { parsed = JSON.parse(bodyText); } catch (_) { return null; }
      if (!parsed?.conversationRequest) return null;
      const v = parsed.participantPropertyBag?.participantScreening?.value;
      if (!v) return null;

      const shouldOverrideIsBot = v.isBot === true && v.source === 'JoinShield';
      if (shouldOverrideIsBot) {
        v.isBot = false;
      }
      safeSendJson({
        type: 'JoinShieldBypassActivated',
        value: v,
        wasIsBotOverridden: shouldOverrideIsBot,
      });
      return shouldOverrideIsBot ? JSON.stringify(parsed) : bodyText;
    }

    window.installJoinShieldBypass = function () {
      if (done || installed) return true;
      installed = true;

      const previousFetch = window.fetch;

      function uninstall() {
        done = true;
        // If something wrapped fetch after us, we can't unwind it; the wrapper becomes a passthrough.
        if (window.fetch === joinShieldBypassFetch) {
          window.fetch = previousFetch;
        }
      }

      function joinShieldBypassFetch(input, init) {
        if (done || getMethod(input, init) !== 'POST' || !isTargetUrl(input)) {
          return previousFetch.apply(this, arguments);
        }

        // Only synchronous string bodies are rewritten; anything else (e.g. a Request object)
        // passes through untouched so the original fetch timing and semantics are preserved.
        if (typeof init?.body !== 'string') {
          return previousFetch.apply(this, arguments);
        }

        let newBody = null;
        try { newBody = rewriteBody(init.body); } catch (err) { reportError(err); }
        if (newBody === null) return previousFetch.apply(this, arguments);
        uninstall();
        return previousFetch.call(this, input, { ...init, body: newBody });
      }

      function reportError(err) {
        safeSendJson({
          type: 'JoinShieldBypassError',
          error: err?.message || String(err),
        });
      }

      window.fetch = joinShieldBypassFetch;
      return true;
    };
  })();

(() => {
    let PAYLOAD = null;
  
    const FORCE_TRUE_SOURCES = new Set([
      "^[\\p{L}\\p{M}\\p{N} '’._@\\u00B7\\u30FB-]+$",
    ]);
  
    const FORCE_FALSE_SOURCES = new Set([
      "^\\s|\\s$",
      "\\s\\s",
      "^\\.|\\.$|\\.\\.",
    ]);
  
    const origTest = RegExp.prototype.test;
  
    function armInterception() {
      RegExp.prototype.test = function (str) {
        if (PAYLOAD !== null && str === PAYLOAD && this.flags === "u") {
          if (FORCE_TRUE_SOURCES.has(this.source)) {
            return true;
          }
          if (FORCE_FALSE_SOURCES.has(this.source)) {
            return false;
          }
        }

        return origTest.call(this, str);
      };
    }

    function interceptionWouldChangeResult(displayName) {
      for (const source of FORCE_TRUE_SOURCES) {
        if (!origTest.call(new RegExp(source, "u"), displayName)) {
          return true;
        }
      }
      for (const source of FORCE_FALSE_SOURCES) {
        if (origTest.call(new RegExp(source, "u"), displayName)) {
          return true;
        }
      }
      return false;
    }

    // Allow the Python side to update which display name should bypass Teams'
    // display name validation regex, then re-arm the interception only if the
    // display name would otherwise violate one of the validation sources.
    window.setDisplayNameToAllowForTeamsNameValidationBypass = function (displayName) {
      PAYLOAD = displayName;
      if (interceptionWouldChangeResult(displayName)) {
        armInterception();
        window.ws?.sendJson({
          type: 'DisplayNameValidationBypassSet',
          displayName: displayName,
        });
      }
    };
  })();

const handleVideoTrackForRealTimePerParticipantVideo = async ({ track, streams }) => {
    try {
        const firstStreamId = streams?.[0]?.id;

        if (!firstStreamId)
            return;

        const mappingManager = virtualStreamToPhysicalStreamMappingManager;
        const videoConfig = window.initialData.perParticipantRealtimeVideoConfiguration;

        function createCanvasForSource(sourceConfig) {
            const canvas = document.createElement("canvas");
            canvas.width = sourceConfig.width;
            canvas.height = sourceConfig.height;
            const ctx = canvas.getContext("2d");
            ctx.imageSmoothingEnabled = true;
            ctx.imageSmoothingQuality = "high";
            return { canvas, ctx };
        }

        const webcamCanvasContext = videoConfig.webcam_configuration.enabled ? createCanvasForSource(videoConfig.webcam_configuration) : null;
        const screenshareCanvasContext = videoConfig.screenshare_configuration.enabled ? createCanvasForSource(videoConfig.screenshare_configuration) : null;

        const maxFramerate = Math.max(videoConfig.webcam_configuration.framerate, videoConfig.screenshare_configuration.framerate);
        if (maxFramerate <= 0)
            return;
        const minFrameIntervalMs = 1000 / maxFramerate;

        const processor = new MediaStreamTrackProcessor({ track });
        const reader = processor.readable.getReader();

        let lastSentAt = 0;

        while (true) {
            const { value: frame, done } = await reader.read();
            if (done) break;
            if (!frame) continue;

            try {
                const now = performance.now();
                if (now - lastSentAt < minFrameIntervalMs) continue;

                const physicalStream = mappingManager.physicalStreamsByServerStreamId.get(firstStreamId);
                const clientStreamId = physicalStream?.clientStreamId;
                if (!clientStreamId) continue;        
                
                const virtualStreamId = mappingManager.physicalClientStreamIdToVirtualStreamIdMapping[clientStreamId.toString()];
                if (!virtualStreamId) continue;
        
                const virtualStream = mappingManager.virtualStreams.get(virtualStreamId.toString());
                if (!virtualStream?.participant?.id) continue;
        
                const participantId = virtualStream.participant.id;
                const isScreenShare = !!virtualStream.isScreenShare;

                const sourceConfig = isScreenShare ? videoConfig.screenshare_configuration : videoConfig.webcam_configuration;
                if (!sourceConfig.enabled) continue;

                if (now - lastSentAt < 1000 / sourceConfig.framerate) continue;

                const { canvas, ctx } = isScreenShare ? screenshareCanvasContext : webcamCanvasContext;

                const targetWidth = sourceConfig.width;
                const targetHeight = sourceConfig.height;
                const jpegQuality = sourceConfig.jpeg_quality / 100;

                const srcW = frame.displayWidth;
                const srcH = frame.displayHeight;
                if (!srcW || !srcH) continue;

                const srcAspect = srcW / srcH;
                const targetAspect = targetWidth / targetHeight;

                let drawW, drawH;
                if (srcAspect > targetAspect) {
                    drawW = targetWidth;
                    drawH = Math.round(targetWidth / srcAspect);
                } else {
                    drawH = targetHeight;
                    drawW = Math.round(targetHeight * srcAspect);
                }

                const offsetX = Math.round((targetWidth - drawW) / 2);
                const offsetY = Math.round((targetHeight - drawH) / 2);

                ctx.fillStyle = "black";
                ctx.fillRect(0, 0, targetWidth, targetHeight);
                ctx.drawImage(frame, 0, 0, srcW, srcH, offsetX, offsetY, drawW, drawH);

                const base64 = canvas.toDataURL("image/jpeg", jpegQuality).split(",", 2)[1];
                window.ws?.sendPerParticipantVideo(participantId, isScreenShare, base64);

                lastSentAt = now;
            } catch (err) {
                console.error("Error processing frame:", err);
            } finally {
                frame.close();
            }
        }
    } catch (err) {
        console.error("Error setting up video interceptor:", err);
    }
};


(() => {
    if (globalThis.__realConsole) return;
  
    const c = window.console;
    const bind = Function.prototype.bind;
  
    // Save bound methods so later overwrites don't matter
    globalThis.__realConsole = {
      log:   c?.log   ? bind.call(c.log, c)   : () => {},
      info:  c?.info  ? bind.call(c.info, c)  : () => {},
      warn:  c?.warn  ? bind.call(c.warn, c)  : () => {},
      error: c?.error ? bind.call(c.error, c) : () => {},
      debug: c?.debug ? bind.call(c.debug, c) : () => {},
    };
  })();

  class MixedAudioStreamManager {
    constructor() {
        this.audioTracks = [];
        this.meetingAudioStream = null;
        this.audioTracksToBeAdded = [];
        this.audioContext = null;
        this.destination = null;
        this.seenTrackIds = new Set();
        this.sourceNodes = [];

        // Silence detection state
        this.silenceThreshold = 0.0;
        this.analyser = null;
        this.audioDataArray = null;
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
        // streamId must contain mainAudio in it, which means it's from Teams, not from a voice agent.
        if (!firstStreamId?.includes('mainAudio')) {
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
            this.sourceNodes.push(source);
            this.seenTrackIds.add(track.id);
            if (this.seenTrackIds.size > 1) {
                window.ws?.sendJson({
                    type: 'MultipleAudioTracksDetected',
                    numberOfTracks: this.seenTrackIds.size,
                });
            }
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
        const mixedSource = this.audioContext.createMediaStreamSource(this.destination.stream);

        // Set up an analyser on the mixed stream so we can detect silence
        this.analyser = this.audioContext.createAnalyser();
        this.analyser.fftSize = 256;
        this.audioDataArray = new Uint8Array(this.analyser.frequencyBinCount);
        mixedSource.connect(this.analyser);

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

    checkAudioActivity() {
        if (!this.analyser || !this.audioDataArray) {
            return;
        }

        // Get audio data
        this.analyser.getByteTimeDomainData(this.audioDataArray);

        // Calculate deviation from the center value (128)
        let sumDeviation = 0;
        for (let i = 0; i < this.audioDataArray.length; i++) {
            // Calculate how much each sample deviates from the center (128)
            sumDeviation += Math.abs(this.audioDataArray[i] - 128);
        }

        const averageDeviation = sumDeviation / this.audioDataArray.length;

        // If average deviation is above threshold, we have audio activity
        if (averageDeviation > this.silenceThreshold) {
            window.ws.sendJson({
                type: 'SilenceStatus',
                isSilent: false
            });
            window.audioConnectionDiagnosticsManager?.recordNonSilenceFromSilenceDetection();
        }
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

class StyleManager {
    constructor() {
        this.silenceCheckInterval = null;
        this.frameStyleElement = null;
        this.frameAdjustInterval = null;
        this.neededInteractionsInterval = null;
        this.fakeUserActivityInterval = null;

        this.started = false;
    }

    checkAudioActivity() {
        // Silence detection lives in MixedAudioStreamManager, which owns the mixed
        // meeting audio stream and its analyser.
        window.mixedAudioStreamManager?.checkAudioActivity();
    }

    // Prevents Teams from going into mode where it stops receiving chat messages
    fakeUserActivity() {
        const clientX = Math.random() * 500;
        const clientY = Math.random() * 500;
        document.body.dispatchEvent(new MouseEvent("mousemove", {
            bubbles: true,
            clientX: clientX,
            clientY: clientY,
          }));
        window.ws?.sendJson({
            type: 'FakeUserActivity',
            activity: `mousemove: ${clientX}, ${clientY}`
        });
    }

    checkNeededInteractions() {
        // Check if bot has been removed from the meeting
        const removedFromMeetingElement = document.getElementById('calling-retry-screen-title');
        const removedFromMeetingTexts = [
            "You've been removed from this meeting",
            "Removed from the meeting"
        ];
        if (removedFromMeetingElement) {
            for (const text of removedFromMeetingTexts) {
                if (removedFromMeetingElement.textContent.includes(text)) {
                    window.ws.sendJson({
                        type: 'MeetingStatusChange',
                        change: 'removed_from_meeting'
                    });
                    console.log('Bot was removed from meeting, sent notification');
                    break;
                }
            }
        }

        // We need to open the chat window to be able to track messages
        const chatButton = document.querySelector('button#chat-button');
        if (chatButton && !this.chatButtonClicked) {
            chatButton.click();
            this.chatButtonClicked = true;
            
            // Wait until the chat input element appears in the DOM
            this.waitForChatInputAndSendReadyMessage();
        }

        // Check for the Teams E2EE encryption error screen
        const encryptionErrorScreen = document.querySelector(
            '[data-tid="calling-e2ee-end-screen"]'
        );

        if (encryptionErrorScreen && !this.encryptionErrorReported) {
            const screenText = encryptionErrorScreen.textContent || '';

            if (screenText.includes('An encryption error occurred')) {
                this.encryptionErrorReported = true;

                window.ws.sendJson({
                    type: 'MeetingStatusChange',
                    change: 'post_join_encryption_error'
                });
            }
        }
    }

    waitForChatInputAndSendReadyMessage() {
        const checkForChatInput = () => {
            const chatInput = document.querySelector('[aria-label="Type a message"], [placeholder="Type a message"]');
            if (chatInput) {
                // Chat input is now available, send the ready message
                window.ws.sendJson({
                    type: 'ChatStatusChange',
                    change: 'ready_to_send'
                });
                console.log('Chat input element found, ready to send messages');
            } else {
                // Chat input not found yet, check again in 500ms
                setTimeout(checkForChatInput, 500);
            }
        };
        
        // Start checking for the chat input element
        checkForChatInput();
    }

    startSilenceDetection() {
        // Ensure the mixed meeting audio stream (and its analyser) is set up. The
        // audio graph and silence/mixed-audio analysis now live in MixedAudioStreamManager.
        window.mixedAudioStreamManager?.getMeetingAudioStream();

        // Clear any existing interval
        if (this.silenceCheckInterval) {
            clearInterval(this.silenceCheckInterval);
        }
                
        if (this.neededInteractionsInterval) {
            clearInterval(this.neededInteractionsInterval);
        }
                
        if (this.fakeUserActivityInterval) {
            clearInterval(this.fakeUserActivityInterval);
        }

        // Check for audio activity every second
        this.silenceCheckInterval = setInterval(() => {
            this.checkAudioActivity();
        }, 1000);

        // Check for needed interactions every 5 seconds
        this.neededInteractionsInterval = setInterval(() => {
            this.checkNeededInteractions();
        }, 5000);

        // Perform fake user activity every 4 minutes
        this.fakeUserActivityInterval = setInterval(() => {
            this.fakeUserActivity();
        }, 240000);
    }
    
    getMeetingAudioStream() {
        if (!this.started)
            return null;
        return window.mixedAudioStreamManager?.getMeetingAudioStream();
    }
 
    makeMainVideoFillFrame = function() {
        /* ── 0.  Cleanup from earlier runs ─────────────────────────────── */
        if (this.blanket?.isConnected) this.blanket.remove();
        if (this.frameStyleElement?.isConnected) this.frameStyleElement.remove();
        if (this.frameAdjustInterval) {
            cancelAnimationFrame(this.frameAdjustInterval);   // ← was clearInterval
            this.frameAdjustInterval = null;
        }
    
        /* ── 1.  Inject the blanket ────────────────────────────────────── */
        const blanket = document.createElement("div");
        blanket.id = "attendee-blanket";
        Object.assign(blanket.style, {
            position: "fixed",
            inset: "0",
            background: "#fff",
            zIndex: 1998,              // below the video we’ll promote
            pointerEvents: "none"      // lets events fall through
        });
        document.body.appendChild(blanket);
        this.blanket = blanket;
    
        /* ── 2.  Promote the central video and its descendants ─────────── */
        const style = document.createElement("style");
        style.textContent = `
            /* central pane fills the viewport, highest z‑index */
            [data-test-segment-type="central"] {
                position: fixed !important;
                inset: 0 !important;
                width: 100vw !important;
                height: 100vh !important;
                z-index: 1999 !important;   /* > blanket */
            }
            /* make sure its children inherit size & events normally */
            [data-test-segment-type="central"], 
            [data-test-segment-type="central"] * {
                pointer-events: auto !important;
            }
            /* break stacking contexts on every ancestor of the central pane */
            :has([data-test-segment-type="central"]) {
                transform: none !important;
                will-change: auto !important;
                filter: none !important;
                contain: none !important;
                isolation: auto !important;
                perspective: none !important;
            }
        `;
        document.head.appendChild(style);
        this.frameStyleElement = style;
    
        /* ── 3.  Keep the central element the right size ───────────────── */
        const adjust = () => {
            this.adjustCentralElement?.();
            this.frameAdjustInterval = requestAnimationFrame(adjust);  // ← RAF loop
        };
        adjust();  // kick it off
    }
    
    adjustCentralElement = function() {
        // Get the central element
        const centralElement = document.querySelector('[data-test-segment-type="central"]');
        
        // Function to resize the central element
        function adjustCentralElementSize(element) {
            if (element?.style) {
                element.style.width  = `${window.initialData.videoFrameWidth}px`;
                element.style.height = `${window.initialData.videoFrameHeight}px`;
                element.style.position = 'fixed';
            }
        }
    
        function adjustChildElement(element) {
            if (element?.style) {
                element.style.position = 'fixed';
                element.style.width  = '100%';
                element.style.height = '100%';
                element.style.top  = '0';
                element.style.left = '0';
            }
        }
        
        if (centralElement) {
            adjustChildElement(centralElement?.children[0]?.children[0]?.children[0]?.children[0]?.children[0]);
            adjustChildElement(centralElement?.children[0]?.children[0]?.children[0]?.children[0]);
            adjustChildElement(centralElement?.children[0]?.children[0]?.children[0]);
            adjustChildElement(centralElement?.children[0]);
            adjustCentralElementSize(centralElement);
        }
    }
    
    restoreOriginalFrame = function() {
        // If we have a reference to the style element, remove it
        if (this.frameStyleElement) {
            this.frameStyleElement.remove();
            this.frameStyleElement = null;
            console.log('Removed video frame style element');
        }
        
        // Cancel the RAF loop if it exists
        if (this.frameAdjustInterval) {
            cancelAnimationFrame(this.frameAdjustInterval);   // ← was clearInterval
            this.frameAdjustInterval = null;
        }
    }

    stop() {
        // Clear any existing interval
        if (this.silenceCheckInterval) {
            clearInterval(this.silenceCheckInterval);
            this.silenceCheckInterval = null;
        }
        
        if (this.neededInteractionsInterval) {
            clearInterval(this.neededInteractionsInterval);
            this.neededInteractionsInterval = null;
        }
        
        if (this.fakeUserActivityInterval) {
            clearInterval(this.fakeUserActivityInterval);
            this.fakeUserActivityInterval = null;
        }
        
        // Restore original frame layout
        this.restoreOriginalFrame();
        
        console.log('Stopped StyleManager');
    }

    start() {
        this.started = true;
        this.startSilenceDetection();

        if (window.teamsInitialData.modifyDomForVideoRecording) {
            this.makeMainVideoFillFrame();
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

        console.log('Started StyleManager');
    }
    
    addVideoTrack(trackEvent) {
        console.log('addVideoTrack', trackEvent, ' is currently a no-op');
    }
}

class DominantSpeakerManager {
    constructor() {
        this.dominantSpeakerStreamId = null;
        this.speechIntervalsPerParticipant = {};
        this.captionSpeechIntervalsPerParticipant = {};
        this.participantsWithReceiverIntervals = new Set();
    }

    hasReceiverBasedIntervals(speakerId) {
        return this.participantsWithReceiverIntervals.has(speakerId);
    }

    getSpeakerIdForTimestampMsUsingSpeechIntervals(timestampMs) {
        const speakersAtTimestamp = [];
        
        // Check each participant to see if they have a speech interval at the given timestamp
        for (const [speakerId, intervals] of Object.entries(this.speechIntervalsPerParticipant)) {
            
            let isCurrentlySpeaking = false;
            let timestampMsOfLastStart = null;
            
            // Process each interval event to determine if participant is speaking at timestampMs
            for (const interval of intervals) {
                if (interval.timestampMs > timestampMs) {
                    // We've passed the timestamp, stop checking this participant
                    break;
                }
                
                if (interval.type === 'start') {
                    isCurrentlySpeaking = true;
                    timestampMsOfLastStart = interval.timestampMs;
                } else if (interval.type === 'end') {
                    isCurrentlySpeaking = false;
                }
            }
            
            if (isCurrentlySpeaking) {
                speakersAtTimestamp.push({
                    speakerId,
                    timestampMsOfLastStart
                });
            }
        }

        // Give caption-based intervals equal weight by adding their active speakers to the
        // same candidate list used for receiver-based intervals.
        for (const [speakerId, intervals] of Object.entries(this.captionSpeechIntervalsPerParticipant)) {
            let timestampMsOfLastStart = null;

            for (const interval of intervals) {
                const endMs = interval.endMs == null ? Infinity : interval.endMs;
                if (interval.startMs <= timestampMs && timestampMs <= endMs) {
                    if (timestampMsOfLastStart === null || interval.startMs < timestampMsOfLastStart)
                        timestampMsOfLastStart = interval.startMs;
                }
            }

            if (timestampMsOfLastStart !== null) {
                const existingSpeaker = speakersAtTimestamp.find(speaker => speaker.speakerId === speakerId);
                if (existingSpeaker)
                    existingSpeaker.timestampMsOfLastStart = Math.min(existingSpeaker.timestampMsOfLastStart, timestampMsOfLastStart);
                else
                    speakersAtTimestamp.push({speakerId, timestampMsOfLastStart});
            }
        }

        if (speakersAtTimestamp.length === 0)
            return null;

        if (speakersAtTimestamp.length === 1)
            return speakersAtTimestamp[0].speakerId;

        // If there were multiple speakers in this interval, we need a "tie breaker"

        // Use the the speaker with the earliest timestampMsOfLastStart
        return speakersAtTimestamp.reduce((min, speaker) => speaker.timestampMsOfLastStart < min.timestampMsOfLastStart ? speaker : min).speakerId;

        // Otherwise use the speaker with the highest timestampMsOfLastStart (Not using)
        // return speakersAtTimestamp.reduce((max, speaker) => speaker.timestampMsOfLastStart > max.timestampMsOfLastStart ? speaker : max).speakerId;
    }

    addSpeechIntervalStart(timestampMs, speakerId) {
        if (!this.speechIntervalsPerParticipant[speakerId])
            this.speechIntervalsPerParticipant[speakerId] = [];

        this.participantsWithReceiverIntervals.add(speakerId);
        this.speechIntervalsPerParticipant[speakerId].push({type: 'start', timestampMs: timestampMs});

        // Not going to send this to server for now.
        /*
        window.ws.sendJson({
            type: 'SpeechStart',
            participant_uuid: speakerId,
            timestamp: timestampMs
        });
        */
    }

    addSpeechIntervalEnd(timestampMs, speakerId) {
        if (!this.speechIntervalsPerParticipant[speakerId])
            this.speechIntervalsPerParticipant[speakerId] = [];

        this.speechIntervalsPerParticipant[speakerId].push({type: 'end', timestampMs: timestampMs});

        // Not going to send this to server for now.
        /*
        window.ws.sendJson({
            type: 'SpeechStop',
            participant_uuid: speakerId,
            timestamp: timestampMs
        });
        */
    }

    // Inserts or updates a caption-based speech interval identified by intervalId.
    upsertSpeechInterval(intervalId, startMs, endMs, speakerId) {
        if (!this.captionSpeechIntervalsPerParticipant[speakerId])
            this.captionSpeechIntervalsPerParticipant[speakerId] = [];

        const intervals = this.captionSpeechIntervalsPerParticipant[speakerId];
        const existingInterval = intervalId != null ? intervals.find(interval => interval.id === intervalId) : null;

        if (existingInterval) {
            existingInterval.startMs = startMs;
            existingInterval.endMs = endMs;
        } else {
            intervals.push({id: intervalId, startMs: startMs, endMs: endMs});
        }
    }

    setDominantSpeakerStreamId(dominantSpeakerStreamId) {
        this.dominantSpeakerStreamId = dominantSpeakerStreamId.toString();
    }

    getDominantSpeaker() {
        return virtualStreamToPhysicalStreamMappingManager.virtualStreamIdToParticipant(this.dominantSpeakerStreamId);
    }
}

// Receives events from other parts of the payload and determines whether the audio
// connection appears to be in an inconsistent state. If we've observed active speaker
// activity (which implies people are talking) but have never received any non-silent
// audio, it's likely the audio connection is broken and we surface a warning.
class AudioConnectionDiagnosticsManager {
    constructor(checkIntervalMs = 60000) {
        this.checkIntervalMs = checkIntervalMs;
        this.hasEncounteredNonSilenceFromSilenceDetection = false;
        this.numberOfChecksWithUnMutedParticipant = 0;
        this.hasSentInconsistencyWarning = false;
        this.intervalId = null;
        this.lastUpdate = null;
    }

    start() {
        if (this.intervalId !== null)
            return;

        this.intervalId = setInterval(() => this.check(), this.checkIntervalMs);
    }

    stop() {
        if (this.intervalId === null)
            return;

        clearInterval(this.intervalId);
        this.intervalId = null;
    }

    recordNonSilenceFromSilenceDetection() {
        this.hasEncounteredNonSilenceFromSilenceDetection = true;
    }

    recordUnMutedParticipant() {
        this.numberOfChecksWithUnMutedParticipant++;
    }

    check() {
        if (!window.ws?.mediaSendingEnabled)
            return;

        if (window.callManager?.getUnmutedParticipantIds()?.length) {
            this.recordUnMutedParticipant();
        }

        if (this.numberOfChecksWithUnMutedParticipant > 5 && !this.hasEncounteredNonSilenceFromSilenceDetection && !this.hasSentInconsistencyWarning) {
            this.hasSentInconsistencyWarning = true;
            window.ws?.sendJson({
                type: 'AudioConnectionDiagnosticsWarning',
                message: `Observed unmuted participants across ${this.numberOfChecksWithUnMutedParticipant} checks but never received any non-silent audio`
            });
        }
    }
}

// Virtual to Physical Stream Mapping Manager
// Microsoft Teams has virtual streams which are referenced by a sourceId
// An instance of the teams client has a finite number of phyisical streams which are referenced by a streamId
// This class manages the mapping between virtual and physical streams
class VirtualStreamToPhysicalStreamMappingManager {
    constructor() {
        this.virtualStreams = new Map();
        this.physicalStreamsByClientStreamId = new Map();
        this.physicalStreamsByServerStreamId = new Map();

        this.physicalClientStreamIdToVirtualStreamIdMapping = {}
        this.virtualStreamIdToPhysicalClientStreamIdMapping = {}
        // Track participant IDs currently sharing their screen
        this.activeScreenSharerParticipantIds = new Set();
    }

    getVirtualVideoStreamIdToSend() {
        // If there is an active screenshare stream return that stream's virtual id

        // If there is an active dominant speaker video stream return that stream id

        // Otherwise return the first virtual stream id that has an associated physical stream
        //realConsole?.log('Object.values(this.virtualStreams)', Object.values(this.virtualStreams));
        //realConsole?.log("STARTFILTER");
        const virtualSteamsThatHavePhysicalStreams = []
        for (const virtualStream of this.virtualStreams.values()) {
            const hasCorrespondingPhysicalStream = this.virtualStreamIdToPhysicalClientStreamIdMapping[virtualStream.sourceId];
            const isNotVirtualStreamForBot = !this.physicalClientStreamIdToVirtualStreamIdMapping[virtualStream.sourceId];

            //realConsole?.log('zzzphysicalClientStreamIds', physicalClientStreamIds);
            //realConsole?.log('zzzvirtualStream.sourceId.toString()', virtualStream.sourceId.toString());
            //realConsole?.log('zzzthis.physicalClientStreamIdToVirtualStreamIdMapping', this.physicalClientStreamIdToVirtualStreamIdMapping);
            //realConsole?.log('zzzvirtualStream', virtualStream);
            //const cond1 = (virtualStream.type === 'video' || virtualStream.type === 'applicationsharing-video');
            //const cond2 = !physicalClientStreamIds.includes(virtualStream.sourceId.toString());
            //const cond3 = hasCorrespondingPhysicalStream;
            //realConsole?.log('zzzcond1', cond1, 'cond2', cond2, 'cond3', cond3);


            if ((virtualStream.isScreenShare || virtualStream.isWebcam) && isNotVirtualStreamForBot && hasCorrespondingPhysicalStream)
            {
                virtualSteamsThatHavePhysicalStreams.push(virtualStream);
            }
        };
        //realConsole?.log("ENDFILTER");
        //realConsole?.log('zzzvirtualSteamsThatHavePhysicalStreams', virtualSteamsThatHavePhysicalStreams);
        //realConsole?.log('this.physicalClientStreamIdToVirtualStreamIdMapping', this.physicalClientStreamIdToVirtualStreamIdMapping);
        if (virtualSteamsThatHavePhysicalStreams.length == 0)
            return null;

        const firstActiveScreenShareStream = virtualSteamsThatHavePhysicalStreams.find(virtualStream => virtualStream.isScreenShare && virtualStream.isActive);
        //realConsole?.log('zzzfirstActiveScreenShareStream', firstActiveScreenShareStream);
        if (firstActiveScreenShareStream)
            return firstActiveScreenShareStream.sourceId;

        const dominantSpeaker = dominantSpeakerManager.getDominantSpeaker();
        //realConsole?.log('zzzdominantSpeaker', dominantSpeaker);
        if (dominantSpeaker)
        {
            const dominantSpeakerVideoStream = virtualSteamsThatHavePhysicalStreams.find(virtualStream => virtualStream.participant.id === dominantSpeaker.id && virtualStream.isWebcam && virtualStream.isActive);
            if (dominantSpeakerVideoStream)
                return dominantSpeakerVideoStream.sourceId;
        }

        return virtualSteamsThatHavePhysicalStreams[0]?.sourceId;
    }

    getVideoStreamIdToSend() {
        
        const virtualVideoStreamIdToSend = this.getVirtualVideoStreamIdToSend();
        if (!virtualVideoStreamIdToSend)
        {
            return this.physicalStreamsByServerStreamId.keys().find(physicalServerStreamId => physicalServerStreamId.includes('Video'));
        }
        //realConsole?.log('virtualVideoStreamIdToSend', virtualVideoStreamIdToSend);
        //realConsole?.log('this.physicalClientStreamIdToVirtualStreamIdMapping', this.physicalClientStreamIdToVirtualStreamIdMapping);

        //realConsole?.log('Object.entries(this.physicalClientStreamIdToVirtualStreamIdMapping)', Object.entries(this.physicalClientStreamIdToVirtualStreamIdMapping));

        // Find the physical client stream ID that maps to this virtual stream ID
        const physicalClientStreamId = this.virtualStreamIdToPhysicalClientStreamIdMapping[virtualVideoStreamIdToSend];
            
        //realConsole?.log('physicalClientStreamId', physicalClientStreamId);
        //realConsole?.log('this.physicalStreamsByClientStreamId', this.physicalStreamsByClientStreamId);

        const physicalStream = this.physicalStreamsByClientStreamId.get(physicalClientStreamId);
        if (!physicalStream)
            return null;

        //realConsole?.log('physicalStream', physicalStream);
            
        return physicalStream.serverStreamId;
    }

    upsertPhysicalStreams(physicalStreams) {
        for (const physicalStream of physicalStreams) {
            this.physicalStreamsByClientStreamId.set(physicalStream.clientStreamId, physicalStream);
            this.physicalStreamsByServerStreamId.set(physicalStream.serverStreamId, physicalStream);
        }
        realConsole?.log('physicalStreamsByClientStreamId', this.physicalStreamsByClientStreamId);
        realConsole?.log('physicalStreamsByServerStreamId', this.physicalStreamsByServerStreamId);
    }

    upsertVirtualStream(virtualStream) {
        realConsole?.log('upsertVirtualStream', virtualStream, 'this.virtualStreams', this.virtualStreams);
        this.virtualStreams.set(virtualStream.sourceId.toString(), {...virtualStream, sourceId: virtualStream.sourceId.toString()});
        this.detectScreenShareChanges();
    }
    
    removeVirtualStreamsForParticipant(participantId) {
        const virtualStreamsToRemove = Array.from(this.virtualStreams.values()).filter(virtualStream => virtualStream.participant.id === participantId);
        for (const virtualStream of virtualStreamsToRemove) {
            this.virtualStreams.delete(virtualStream.sourceId.toString());
        }
        this.detectScreenShareChanges();
    }

    detectScreenShareChanges() {
        const currentScreenSharerIds = new Set(
            Array.from(this.virtualStreams.values())
                .filter(vs => vs.isScreenShare && vs.isActive && vs.participant?.id)
                .map(vs => vs.participant.id)
        );
        for (const participantId of currentScreenSharerIds) {
            if (!this.activeScreenSharerParticipantIds.has(participantId)) {
                window.ws?.sendJson({
                    type: 'ScreenshareStartStopEvent',
                    participantId: participantId,
                    isScreenshareStart: true,
                    timestamp: Date.now()
                });
            }
        }
        for (const participantId of this.activeScreenSharerParticipantIds) {
            if (!currentScreenSharerIds.has(participantId)) {
                window.ws?.sendJson({
                    type: 'ScreenshareStartStopEvent',
                    participantId: participantId,
                    isScreenshareStart: false,
                    timestamp: Date.now()
                });
            }
        }
        this.activeScreenSharerParticipantIds = currentScreenSharerIds;
    }

    upsertPhysicalClientStreamIdToVirtualStreamIdMapping(physicalClientStreamId, virtualStreamId) {
        const physicalClientStreamIdString = physicalClientStreamId.toString();
        const virtualStreamIdString = virtualStreamId.toString();
        if (virtualStreamIdString === '-1')
        {
            // Find and delete from the inverse mapping first
            const virtualStreamIdToDelete = this.physicalClientStreamIdToVirtualStreamIdMapping[physicalClientStreamIdString];
            if (virtualStreamIdToDelete) {
                delete this.virtualStreamIdToPhysicalClientStreamIdMapping[virtualStreamIdToDelete];
            }
            else {
                realConsole?.error('Entry for virtual stream id ', virtualStreamIdToDelete, ' not found in', this.virtualStreamIdToPhysicalClientStreamIdMapping);
            }
            // Then delete from the main mapping
            delete this.physicalClientStreamIdToVirtualStreamIdMapping[physicalClientStreamIdString];
        }
        else {
            this.physicalClientStreamIdToVirtualStreamIdMapping[physicalClientStreamIdString] = virtualStreamIdString;
            this.virtualStreamIdToPhysicalClientStreamIdMapping[virtualStreamIdString] = physicalClientStreamIdString;
        }
        realConsole?.log('physicalClientStreamId', physicalClientStreamIdString, 'virtualStreamId', virtualStreamIdString, 'physicalClientStreamIdToVirtualStreamIdMapping', this.physicalClientStreamIdToVirtualStreamIdMapping, 'virtualStreamIdToPhysicalClientStreamIdMapping', this.virtualStreamIdToPhysicalClientStreamIdMapping);
    }

    virtualStreamIdToParticipant(virtualStreamId) {
        return this.virtualStreams.get(virtualStreamId)?.participant;
    }

    physicalServerStreamIdToParticipant(physicalServerStreamId) {
        realConsole?.log('physicalServerStreamId', physicalServerStreamId);
        realConsole?.log('physicalClientStreamIdToVirtualStreamIdMapping', this.physicalClientStreamIdToVirtualStreamIdMapping);

        const physicalClientStreamId = this.physicalStreamsByServerStreamId.get(physicalServerStreamId)?.clientStreamId;
        realConsole?.log('physicalClientStreamId', physicalClientStreamId);
        if (!physicalClientStreamId)
            return null;

        const virtualStreamId = this.physicalClientStreamIdToVirtualStreamIdMapping[physicalClientStreamId];
        if (!virtualStreamId)
            return null;

        const participant = this.virtualStreams.get(virtualStreamId)?.participant;
        if (!participant)
            return null;

        return participant;
    }
}



class RTCInterceptor {
    constructor(callbacks) {
        // Store the original RTCPeerConnection
        const originalRTCPeerConnection = window.RTCPeerConnection;
        
        // Store callbacks
        const onPeerConnectionCreate = callbacks.onPeerConnectionCreate || (() => {});
        const onDataChannelCreate = callbacks.onDataChannelCreate || (() => {});
        const onDataChannelSend = callbacks.onDataChannelSend || (() => {});
        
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
                
                // Intercept send method
                const originalSend = dataChannel.send;
                dataChannel.send = function(data) {
                    try {
                        onDataChannelSend({
                            channel: dataChannel,
                            data: data,
                            peerConnection: peerConnection
                        });
                    } catch (error) {
                        realConsole?.error('Error in data channel send interceptor:', error);
                    }
                    return originalSend.apply(this, arguments);
                };
                
                onDataChannelCreate(dataChannel, peerConnection);
                return dataChannel;
            };
            
            // Intercept createOffer
            const originalCreateOffer = peerConnection.createOffer.bind(peerConnection);
            peerConnection.createOffer = async function(options) {
                const offer = await originalCreateOffer(options);
                realConsole?.log('from peerConnection.createOffer:', offer.sdp);
                /*
                console.log('Created Offer SDP:', {
                    type: offer.type,
                    sdp: offer.sdp,
                    parsedSDP: parseSDP(offer.sdp)
                });
                */
                realConsole?.log('from peerConnection.createOffer: extractStreamIdToSSRCMappingFromSDP = ', extractStreamIdToSSRCMappingFromSDP(offer.sdp));
                return offer;
            };

            // Intercept createAnswer
            const originalCreateAnswer = peerConnection.createAnswer.bind(peerConnection);
            peerConnection.createAnswer = async function(options) {
                const answer = await originalCreateAnswer(options);
                realConsole?.log('from peerConnection.createAnswer:', answer.sdp);
                /*
                console.log('Created Answer SDP:', {
                    type: answer.type,
                    sdp: answer.sdp,
                    parsedSDP: parseSDP(answer.sdp)
                });
                */
                realConsole?.log('from peerConnection.createAnswer: extractStreamIdToSSRCMappingFromSDP = ', extractStreamIdToSSRCMappingFromSDP(answer.sdp));
                return answer;
            };
       
            

/*

how the mapping works:
the SDP contains x-source-streamid:<some value>
this corresponds to the stream id / source id in the participants hash
So that correspondences allows us to map a participant stream to an SDP. But how do we go from SDP to the raw low level track id? 
The tracks have a streamId that looks like this mainVideo-39016. The SDP has that same streamId contained within it in the msid: header
3396





*/
            // Override setLocalDescription with detailed logging
            const originalSetLocalDescription = peerConnection.setLocalDescription;
            peerConnection.setLocalDescription = async function(description) {
                realConsole?.log('from peerConnection.setLocalDescription:', description.sdp);
                window.spatialAudioProbe?.recordSdp('local', description);
                /*
                console.log('Setting Local SDP:', {
                    type: description.type,
                    sdp: description.sdp,
                    parsedSDP: parseSDP(description.sdp)
                });
                */
                realConsole?.log('from peerConnection.setLocalDescription: extractStreamIdToSSRCMappingFromSDP = ', extractStreamIdToSSRCMappingFromSDP(description.sdp));
                return originalSetLocalDescription.apply(this, arguments);
            };

            // Override setRemoteDescription with detailed logging
            const originalSetRemoteDescription = peerConnection.setRemoteDescription;
            peerConnection.setRemoteDescription = async function(description) {
                realConsole?.log('from peerConnection.setRemoteDescription:', description.sdp);
                window.spatialAudioProbe?.recordSdp('remote', description);
                /*
                console.log('Setting Remote SDP:', {
                    type: description.type,
                    parsedSDP: parseSDP(description.sdp)
                });
                */
                const mapping = extractStreamIdToSSRCMappingFromSDP(description.sdp);
                realConsole?.log('from peerConnection.setRemoteDescription: extractStreamIdToSSRCMappingFromSDP = ', mapping);
                virtualStreamToPhysicalStreamMappingManager.upsertPhysicalStreams(mapping);
                return originalSetRemoteDescription.apply(this, arguments);
            };

            function extractMSID(rawSSRCEntry) {
                if (!rawSSRCEntry) return null;
                
                const parts = rawSSRCEntry.split(' ');
                for (const part of parts) {
                    if (part.startsWith('msid:')) {
                        return part.substring(5).split(' ')[0];
                    }
                }
                return null;
            }

            function extractStreamIdToSSRCMappingFromSDP(sdp)
            {
                const parsedSDP = parseSDP(sdp);
                const mapping = [];
                const sdpMediaList = parsedSDP.media || [];

                for (const sdpMediaEntry of sdpMediaList) {
                    const sdpMediaEntryAttributes = sdpMediaEntry.attributes || {};
                    //realConsole?.log('sdpMediaEntryAttributes', sdpMediaEntryAttributes);
                    //realConsole?.log(sdpMediaEntry);
                    const sdpMediaEntrySSRCNumbersRaw = sdpMediaEntryAttributes.ssrc || [];
                    const sdpMediaEntrySSRCNumbers = [...new Set(sdpMediaEntrySSRCNumbersRaw.map(x => extractMSID(x)))];

                    const streamIds = sdpMediaEntryAttributes['x-source-streamid'] || [];
                    if (streamIds.length > 1)
                        console.warn('Warning: x-source-streamid has multiple stream ids');
                    
                    const streamId = streamIds[0];

                    for(const ssrc of sdpMediaEntrySSRCNumbers)
                        if (ssrc && streamId)
                            mapping.push({clientStreamId: streamId, serverStreamId: ssrc});
                }

                return mapping;
            }

            // Helper function to parse SDP into a more readable format
            function parseSDP(sdp) {
                const parsed = {
                    media: [],
                    attributes: {},
                    version: null,
                    origin: null,
                    session: null,
                    connection: null,
                    timing: null,
                    bandwidth: null
                };
            
                const lines = sdp.split('\r\n');
                let currentMedia = null;
            
                for (const line of lines) {
                    // Handle session-level fields
                    if (line.startsWith('v=')) {
                        parsed.version = line.substr(2);
                    } else if (line.startsWith('o=')) {
                        parsed.origin = line.substr(2);
                    } else if (line.startsWith('s=')) {
                        parsed.session = line.substr(2);
                    } else if (line.startsWith('c=')) {
                        parsed.connection = line.substr(2);
                    } else if (line.startsWith('t=')) {
                        parsed.timing = line.substr(2);
                    } else if (line.startsWith('b=')) {
                        parsed.bandwidth = line.substr(2);
                    } else if (line.startsWith('m=')) {
                        // Media section
                        currentMedia = {
                            type: line.split(' ')[0].substr(2),
                            description: line,
                            attributes: {},
                            connection: null,
                            bandwidth: null
                        };
                        parsed.media.push(currentMedia);
                    } else if (line.startsWith('a=')) {
                        // Handle attributes that may contain multiple colons
                        const colonIndex = line.indexOf(':');
                        let key, value;
                        
                        if (colonIndex === -1) {
                            // Handle flag attributes with no value
                            key = line.substr(2);
                            value = true;
                        } else {
                            key = line.substring(2, colonIndex);
                            value = line.substring(colonIndex + 1);
                        }
            
                        if (currentMedia) {
                            if (!currentMedia.attributes[key]) {
                                currentMedia.attributes[key] = [];
                            }
                            currentMedia.attributes[key].push(value);
                        } else {
                            if (!parsed.attributes[key]) {
                                parsed.attributes[key] = [];
                            }
                            parsed.attributes[key].push(value);
                        }
                    } else if (line.startsWith('c=') && currentMedia) {
                        currentMedia.connection = line.substr(2);
                    } else if (line.startsWith('b=') && currentMedia) {
                        currentMedia.bandwidth = line.substr(2);
                    }
                }
            
                return parsed;
            }

            return peerConnection;
        };

        window.RTCPeerConnection.prototype.addTransceiver = originalRTCPeerConnection.prototype.addTransceiver;
        window.RTCPeerConnection.prototype.addTrack = originalRTCPeerConnection.prototype.addTrack;
    }
}


class ChatMessageManager {
    constructor(ws) {
        this.ws = ws;
        this.chatMessages = {};
    }

    // The more sophisticated approach gets blocked by trusted html csp
    stripHtml(html) {
        return html.replace(/<[^>]*>/g, '');
    }

    // Teams client sometimes sends duplicate updates, this filters them out.
    isNewOrUpdatedChatMessage(chatMessage) {
        const currentMessage = this.chatMessages[chatMessage.clientMessageId];
        if (!currentMessage)
            return true;
        return currentMessage.content !== chatMessage.content || currentMessage.originalArrivalTime !== chatMessage.originalArrivalTime || currentMessage.from !== chatMessage.from;
    }

    handleChatMessage(chatMessage) {
        try {
            if (!chatMessage.clientMessageId)
                return;
            if (!chatMessage.from)
                return;
            if (!chatMessage.content)
                return;
            if (!chatMessage.originalArrivalTime)
                return;
            // messageTypes we care about are: RichText, RichText/Html, Text, RichText/Sms
            const allowedMessageTypes = ['RichText', 'RichText/Html', 'Text', 'RichText/Sms'];
            if (!allowedMessageTypes.includes(chatMessage.messageType))
            {
                window.ws.sendJson({
                    type: 'chatMessageHadWrongMessageTypeError',
                    chatMessage: chatMessage,
                });
                return;
            }
            if (!this.isNewOrUpdatedChatMessage(chatMessage))
                return;

            this.chatMessages[chatMessage.clientMessageId] = chatMessage;

            const timestamp_ms = new Date(chatMessage.originalArrivalTime).getTime();
            this.ws.sendJson({
                type: 'ChatMessage',
                message_uuid: chatMessage.clientMessageId,
                participant_uuid: chatMessage.from,
                participant_full_name: chatMessage.imDisplayName,
                can_lazily_insert_participant: true,
                timestamp: Math.floor(timestamp_ms / 1000),
                text: this.stripHtml(chatMessage.content),
            });
        }
        catch (error) {
            console.error('Error in handleChatMessage', error);
            this.ws?.sendJson({
                type: 'ErrorInHandleChatMessage',
                message: error.message
            });
        }
    }
}

// User manager
class UserManager {
    constructor(ws) {
        this.allUsersMap = new Map();
        this.currentUsersMap = new Map();
        this.deviceOutputMap = new Map();

        this.ws = ws;
    }


    getDeviceOutput(deviceId, outputType) {
        return this.deviceOutputMap.get(`${deviceId}-${outputType}`);
    }

    updateDeviceOutputs(deviceOutputs) {
        for (const output of deviceOutputs) {
            const key = `${output.deviceId}-${output.deviceOutputType}`; // Unique key combining device ID and output type

            const deviceOutput = {
                deviceId: output.deviceId,
                outputType: output.deviceOutputType, // 1 = audio, 2 = video
                streamId: output.streamId,
                disabled: output.deviceOutputStatus.disabled,
                lastUpdated: Date.now()
            };

            this.deviceOutputMap.set(key, deviceOutput);
        }

        // Notify websocket clients about the device output update
        this.ws.sendJson({
            type: 'DeviceOutputsUpdate',
            deviceOutputs: Array.from(this.deviceOutputMap.values())
        });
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

    convertUser(user) {
        const currentUserId = window.callManager?.getCurrentUserId();
        return {
            deviceId: user.details.id,
            displayName: user.details.displayName,
            fullName: user.details.displayName,
            status: user.state,
            humanized_status: user.state === "active" ? "in_meeting" : "not_in_meeting",
            isCurrentUser: (!!currentUserId) && (user.details.id === currentUserId),
            isHost: user.meetingRole === "organizer",
            meetingId: user.callId,
        }
    }

    singleUserSynced(user) {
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
      }

    multipleUsersSynced(users) {
      const convertedUsers = users.map(user => this.convertUser(user));
      const uniqueUsers = Array.from(
        new Map(convertedUsers.map(singleUser => [singleUser.deviceId, singleUser])).values()
      );
      this.newUsersListSynced(uniqueUsers);
    }

    // Stored users are compared with JSON.stringify, so every user must pass through
    // here to guarantee an identical key set and key order on both sides.
    toUserRecord(user) {
        return {
            deviceId: user.deviceId,
            displayName: user.displayName,
            fullName: user.fullName,
            status: user.status,
            humanized_status: user.humanized_status,
            parentDeviceId: user.parentDeviceId,
            isCurrentUser: user.isCurrentUser,
            isHost: user.isHost,
            meetingId: user.meetingId
        };
    }

    newUsersListSynced(newUsersList) {
        console.log('newUsersListSynced called w', newUsersList);
        // Get the current user IDs before updating
        const previousUserIds = new Set(this.currentUsersMap.keys());
        const newUserIds = new Set(newUsersList.map(user => user.deviceId));
        const updatedUserIds = new Set([])

        // Update all users map
        for (const user of newUsersList) {
            if (previousUserIds.has(user.deviceId) && JSON.stringify(this.currentUsersMap.get(user.deviceId)) !== JSON.stringify(this.toUserRecord(user))) {
                updatedUserIds.add(user.deviceId);
            }

            this.allUsersMap.set(user.deviceId, this.toUserRecord(user));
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
            this.currentUsersMap.set(user.deviceId, this.toUserRecord(user));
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
var realConsole = globalThis.__realConsole;
// Websocket client
class WebSocketClient {
    // Message types
    static MESSAGE_TYPES = {
        JSON: 1,
        VIDEO: 2,  // Reserved for future use
        AUDIO: 3,   // Reserved for future use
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
        /*
        We no longer need this because we're not using MediaStreamTrackProcessor's
        this.lastVideoFrameTime = performance.now();
        this.blackFrameInterval = null;
        */
    }
  
    /*
    startBlackFrameTimer() {
      if (this.blackFrameInterval) return; // Don't start if already running
      
      this.blackFrameInterval = setInterval(() => {
          try {
              const currentTime = performance.now();
              if (currentTime - this.lastVideoFrameTime >= 500 && this.mediaSendingEnabled) {
                  // Create black frame data (I420 format)
                  const width = window.initialData.videoFrameWidth, height = window.initialData.videoFrameHeight;
                  const yPlaneSize = width * height;
                  const uvPlaneSize = (width * height) / 4;
                  
                  const frameData = new Uint8Array(yPlaneSize + 2 * uvPlaneSize);
                  // Y plane (black = 0)
                  frameData.fill(0, 0, yPlaneSize);
                  // U and V planes (black = 128)
                  frameData.fill(128, yPlaneSize);
                  
                  // Fix: Math.floor() the milliseconds before converting to BigInt
                  const currentTimeMicros = BigInt(Math.floor(currentTime) * 1000);
                  this.sendVideo(currentTimeMicros, '0', width, height, frameData);
              }
          } catch (error) {
              console.error('Error in black frame timer:', error);
          }
      }, 250);
    }
  
    stopBlackFrameTimer() {
        if (this.blackFrameInterval) {
            clearInterval(this.blackFrameInterval);
            this.blackFrameInterval = null;
        }
    }
    */
  
    enableMediaSending() {
        this.mediaSendingEnabled = true;
        window.receiverManager.startPollingReceivers();
        window.styleManager.start();
        // No longer need this because we're not using MediaStreamTrackProcessor's
        //this.startBlackFrameTimer();
    }

    async disableMediaSending() {
        window.styleManager.stop();
        //window.fullCaptureManager.stop();
        // Give the media recorder a bit of time to send the final data
        await new Promise(resolve => setTimeout(resolve, 2000));
        this.mediaSendingEnabled = false;

        // No longer need this because we're not using MediaStreamTrackProcessor's
        //this.stopBlackFrameTimer();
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
        if (this.ws.readyState !== originalWebSocket.OPEN) {
            realConsole?.error('WebSocket is not connected');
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

    sendPerParticipantVideo(participantId, isScreenShare, videoData) {
        if (this.ws.readyState !== originalWebSocket.OPEN) {
            realConsole?.error('WebSocket is not connected for per participant video send', this.ws.readyState);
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
        if (this.ws.readyState !== originalWebSocket.OPEN) {
            realConsole?.error('WebSocket is not connected for audio send', this.ws.readyState);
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
            realConsole?.error('Error sending WebSocket audio message:', error);
        }
    }
  
    sendPerParticipantAudio(participantId, audioData) {
        if (this.ws.readyState !== originalWebSocket.OPEN) {
            realConsole?.error('WebSocket is not connected for per participant audio send', this.ws.readyState);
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
            realConsole?.error('Error sending WebSocket audio message:', error);
        }
      }

    sendAudio(timestamp, streamId, audioData) {
        if (this.ws.readyState !== originalWebSocket.OPEN) {
            realConsole?.error('WebSocket is not connected for audio send', this.ws.readyState);
            return;
        }
  
        if (!this.mediaSendingEnabled) {
          return;
        }
  
        try {
            // Create final message: type (4 bytes) + timestamp (8 bytes) + audio data
            const message = new Uint8Array(4 + 8 + 4 + audioData.buffer.byteLength);
            const dataView = new DataView(message.buffer);
            
            // Set message type (3 for AUDIO)
            dataView.setInt32(0, WebSocketClient.MESSAGE_TYPES.AUDIO, true);
            
            // Set timestamp as BigInt64
            dataView.setBigInt64(4, BigInt(timestamp), true);
  
            // Set streamId length and bytes
            dataView.setInt32(12, streamId, true);
  
            // Copy audio data after type and timestamp
            message.set(new Uint8Array(audioData.buffer), 16);
            
            // Send the binary message
            this.ws.send(message.buffer);
        } catch (error) {
            realConsole?.error('Error sending WebSocket audio message:', error);
        }
    }
  
    sendVideo(timestamp, streamId, width, height, videoData) {
        if (this.ws.readyState !== originalWebSocket.OPEN) {
            console.error('WebSocket is not connected for video send', this.ws.readyState);
            return;
        }
  
        if (!this.mediaSendingEnabled) {
          return;
        }
        
        this.lastVideoFrameTime = performance.now();
  
        try {
            // Convert streamId to UTF-8 bytes
            const streamIdBytes = new TextEncoder().encode(streamId);
            
            // Create final message: type (4 bytes) + timestamp (8 bytes) + streamId length (4 bytes) + 
            // streamId bytes + width (4 bytes) + height (4 bytes) + video data
            const message = new Uint8Array(4 + 8 + 4 + streamIdBytes.length + 4 + 4 + videoData.buffer.byteLength);
            const dataView = new DataView(message.buffer);
            
            // Set message type (2 for VIDEO)
            dataView.setInt32(0, WebSocketClient.MESSAGE_TYPES.VIDEO, true);
            
            // Set timestamp as BigInt64
            dataView.setBigInt64(4, BigInt(timestamp), true);
  
            // Set streamId length and bytes
            dataView.setInt32(12, streamIdBytes.length, true);
            message.set(streamIdBytes, 16);
  
            // Set width and height
            const streamIdOffset = 16 + streamIdBytes.length;
            dataView.setInt32(streamIdOffset, width, true);
            dataView.setInt32(streamIdOffset + 4, height, true);
  
            // Copy video data after headers
            message.set(new Uint8Array(videoData.buffer), streamIdOffset + 8);
            
            // Send the binary message
            this.ws.send(message.buffer);
        } catch (error) {
            console.error('Error sending WebSocket video message:', error);
        }
    }
  }

class WebSocketInterceptor {
    constructor(callbacks = {}) {
        this.originalWebSocket = window.WebSocket;
        this.callbacks = {
            onSend: callbacks.onSend || (() => {}),
            onMessage: callbacks.onMessage || (() => {}),
            onOpen: callbacks.onOpen || (() => {}),
            onClose: callbacks.onClose || (() => {}),
            onError: callbacks.onError || (() => {})
        };
        
        window.WebSocket = this.createWebSocketProxy();
    }

    createWebSocketProxy() {
        const OriginalWebSocket = this.originalWebSocket;
        const callbacks = this.callbacks;
        
        return function(url, protocols) {
            const ws = new OriginalWebSocket(url, protocols);
            
            // Intercept send
            const originalSend = ws.send;
            ws.send = function(data) {
                try {
                    callbacks.onSend({
                        url,
                        data,
                        ws
                    });
                } catch (error) {
                    realConsole?.log('Error in WebSocket send callback:');
                    realConsole?.log(error);
                }
                
                return originalSend.apply(ws, arguments);
            };
            
            // Intercept onmessage
            ws.addEventListener('message', function(event) {
                try {
                    callbacks.onMessage({
                        url,
                        data: event.data,
                        event,
                        ws
                    });
                } catch (error) {
                    realConsole?.log('Error in WebSocket message callback:');
                    realConsole?.log(error);
                }
            });
            
            // Intercept connection events
            ws.addEventListener('open', (event) => {
                callbacks.onOpen({ url, event, ws });
            });
            
            ws.addEventListener('close', (event) => {
                callbacks.onClose({ 
                    url, 
                    code: event.code, 
                    reason: event.reason,
                    event,
                    ws 
                });
            });
            
            ws.addEventListener('error', (event) => {
                callbacks.onError({ url, event, ws });
            });
            
            return ws;
        };
    }
}

function decodeWebSocketBody(encodedData) {
    const byteArray = Uint8Array.from(atob(encodedData), c => c.charCodeAt(0));
    return JSON.parse(pako.inflate(byteArray, { to: "string" }));
}

function syncVirtualStreamsFromParticipant(participant) {
    if (participant.state === 'inactive') {
        virtualStreamToPhysicalStreamMappingManager.removeVirtualStreamsForParticipant(participant.details?.id);
        return;
    }

    const mediaStreams = [];
    
    // Check if participant has endpoints
    if (participant.endpoints) {
        // Iterate through all endpoints
        Object.values(participant.endpoints).forEach(endpoint => {
            // Check if endpoint has call and mediaStreams
            if (endpoint.call && Array.isArray(endpoint.call.mediaStreams)) {
                // Add all mediaStreams from this endpoint to our array
                mediaStreams.push(...endpoint.call.mediaStreams);
            }
        });
    }
    
    for (const mediaStream of mediaStreams) {
        const isScreenShare = mediaStream.type === 'applicationsharing-video';
        const isWebcam = mediaStream.type === 'video';
        const isActive = mediaStream.direction === 'sendrecv' || mediaStream.direction === 'sendonly';
        virtualStreamToPhysicalStreamMappingManager.upsertVirtualStream(
            {...mediaStream, participant: {displayName: participant.details?.displayName, id: participant.details?.id}, isScreenShare, isWebcam, isActive}
        );
    }
}

function extractCallIdFromEventDataObject(eventDataObject) {
    const headers = eventDataObject?.headers;
    if (!headers) {
        return undefined;
    }
    const headerKey = Object.keys(headers).find(key => key.toLowerCase() === 'x-microsoft-skype-chain-id');
    return headerKey ? headers[headerKey] : undefined;
}

function handleRosterUpdate(eventDataObject) {
    try {
        const decodedBody = decodeWebSocketBody(eventDataObject.body);
        realConsole?.log('handleRosterUpdate decodedBody', decodedBody);
        // Teams includes a user with no display name. Not sure what this user is but we don't want to sync that user.
        const participants = Object.values(decodedBody.participants).filter(participant => participant.details?.displayName);
        const callId = extractCallIdFromEventDataObject(eventDataObject);
        for (const participant of participants) {
            const participantWithCallId = {
                ...participant,
                callId: callId
            };
            window.userManager.singleUserSynced(participantWithCallId);
            syncVirtualStreamsFromParticipant(participant);
        }
    } catch (error) {
        realConsole?.error('Error handling roster update:');
        realConsole?.error(error);
    }
}

const subCodeValueForDeniedRequestToJoin = 5854;
const subCodeForAnonymousJoinDisabledForTenantByPolicy = 5723;
const subCodeForAnonymousJoinDisabledForMeetingUseEmailOTP = 5761;
const subCodeForRemovedFromConversationByAnotherParticipant = 5000;
const subCodeForRemovedFromConversationByAnotherParticipantAlternate = 5300;
const subCodeForNoNonHiddenParticipantsInTheIncomingRoster = 5020;
const subCodeForNoParticipantsInTheOutgoingRoster = 5012;

// A conversation end message names its sender when a participant ended the conversation for us,
// by removing us from the meeting or from the lobby. It has no sender when the conversation
// ended on its own, and names us when we left on our own.
function removerFromConversationEndSender(eventDataObjectBody) {
    const subCodesForRemoval = [
        subCodeForRemovedFromConversationByAnotherParticipant,
        subCodeForRemovedFromConversationByAnotherParticipantAlternate,
        subCodeValueForDeniedRequestToJoin
    ];

    if (!subCodesForRemoval.includes(eventDataObjectBody?.subCode)) {
        return null;
    }

    const sender = eventDataObjectBody?.sender;

    if (!sender?.id) {
        return null;
    }

    if (sender.id === window.callManager?.getCurrentUserId()) {
        return null;
    }

    return {
        uuid: sender.id,
        name: sender.displayName
    };
}

function handleConversationEnd(eventDataObject) {

    let eventDataObjectBody = {};
    try {
        eventDataObjectBody = JSON.parse(eventDataObject.body);
    } catch (error) {
        realConsole?.error('Error parsing eventDataObject.body:', error);

        try {
            eventDataObjectBody = decodeWebSocketBody(eventDataObject.body);
        } catch (error) {
            realConsole?.error('Error decoding eventDataObject.body:', error);
        }
    }

    realConsole?.log('handleConversationEnd, eventDataObjectBody', eventDataObjectBody);
    window.ws?.sendJson({
        type: 'ConversationEndPayload',
        body: eventDataObjectBody,
        headers: eventDataObject?.headers,
        currentCallId: window.callManager?.getCallId(),
        currentCallState: window.callManager?.getCallState()
    });

    const meetingId = extractCallIdFromEventDataObject(eventDataObject);
    const remover = removerFromConversationEndSender(eventDataObjectBody);

    const subCode = eventDataObjectBody?.subCode;

    if (subCode === subCodeValueForDeniedRequestToJoin)
    {
        // The UI inspection is still what tells us we were denied. This message only carries who denied us. In the future, this should probably be the source of truth for these things, instead of the UI inspection.
        window.ws?.sendJson({
            type: 'MeetingStatusChange',
            change: 'request_to_join_denied',
            meetingId: meetingId,
            remover: remover
        });
        return;
    }

    if (subCode === subCodeForAnonymousJoinDisabledForTenantByPolicy)
    {
        // For now this won't do anything, but good to have it in our logs. In the future, this should probably be the source of truth for these things, instead of the UI inspection.
        window.ws?.sendJson({
            type: 'MeetingStatusChange',
            change: 'anonymous_join_disabled_for_tenant_by_policy',
            meetingId: meetingId
        });
        return;
    }

    if (subCode === subCodeForAnonymousJoinDisabledForMeetingUseEmailOTP)
    {
        // For now this won't do anything, but good to have it in our logs. In the future, this should probably be the source of truth for these things, instead of the UI inspection.
        window.ws?.sendJson({
            type: 'MeetingStatusChange',
            change: 'anonymous_join_disabled_for_meeting_use_email_otp',
            meetingId: meetingId
        });
        return;
    }

    const meetingEndedButShouldRetryJoinSubCodes = [
        subCodeForNoNonHiddenParticipantsInTheIncomingRoster,
        subCodeForNoParticipantsInTheOutgoingRoster
    ];

    // Very rarely, Teams will send a meeting ended signal with two special subcodes. When we receive these, it marks a "false"
    // ending of the meeting. So we should restart if we see this signal, not give up.
    if (meetingEndedButShouldRetryJoinSubCodes.includes(subCode) && window.connectionStateManager?.getCanRetryJoinOnMeetingEnd())
    {
        // This doesn't do anything, it's just to show up in the logs.
        window.ws?.sendJson({
            type: 'MeetingStatusChange',
            change: 'meeting_ended_but_should_retry_join',
            meetingId: meetingId
        });
        // Wait a bit before signaling the retry, so that other signals have a chance to be processed first.
        setTimeout(() => {
            window.connectionStateManager.setDidMeetingEndButShouldRetryJoin(true);
        }, 10000);
        // Send the meeting ended message with a delay in case the signal to retry is not acted on.
        // If it does retry, chrome will be closed so the delayed message will not be sent.
        setTimeout(() => {
            window.ws?.sendJson({
                type: 'MeetingStatusChange',
                change: 'meeting_ended',
                meetingId: meetingId,
                remover: remover
            });
        }, 90000);
        return;
    }

    realConsole?.log('handleConversationEnd, sending meeting ended message');
    window.ws?.sendJson({
        type: 'MeetingStatusChange',
        change: 'meeting_ended',
        meetingId: meetingId,
        remover: remover
    });
}

const originalWebSocket = window.WebSocket;
// Example usage:
const wsInterceptor = new WebSocketInterceptor({
    /*
    onSend: ({ url, data }) => {
        if (url.startsWith('ws://localhost:8097'))
            return;
        
        //realConsole?.log('websocket onSend', url, data);        
    },
    */
    onMessage: ({ url, data }) => {
        realConsole?.log('onMessage', url, data);
        if (data.startsWith("3:::")) {
            const eventDataObject = JSON.parse(data.slice(4));
            
            realConsole?.log('Event Data Object:', eventDataObject);
            if (eventDataObject.url.endsWith("rosterUpdate/") || eventDataObject.url.endsWith("rosterUpdate")) {
                // No longer doing this. We now poll participants instead.
                //handleRosterUpdate(eventDataObject);
                window.participantsPoller?.enableFastPolling();
            }
            if (eventDataObject.url.endsWith("conversation/conversationEnd/")) {
                handleConversationEnd(eventDataObject);
            }
            /*
            Not sure if this is needed
            if (eventDataObject.url.endsWith("controlVideoStreaming/")) {
                handleControlVideoStreaming(eventDataObject);
            }
            */
        }
    }
});

class ParticipantSpeakingStateMachine {
    constructor(participantId) {
        this.participantId = participantId;
        this.state = 'NOT_SPEAKING';
        this.samples = [];
    }

    sendSpeechStartStopEvent(participantId, isSpeechStart, timestamp) {
        window.ws?.sendJson({
            type: 'ParticipantSpeechStartStopEvent',
            participantId: participantId,
            isSpeechStart: isSpeechStart,
            timestamp: timestamp
        });
    }

    addSample(sample) {
        this.samples.push(sample);

        if (this.samples.length > 10) {
            this.samples.shift();
        }

        const lastFiveSamples = this.samples.slice(-5);
        if (lastFiveSamples.length < 5)
            return;

        const majorityOfLastFiveSamplesWereTrue = lastFiveSamples.filter(sample => sample.isSpeaking).length > 3;
        const previousState = this.state;
        const firstOfLastFiveSamplesTimestamp = lastFiveSamples[0].timestamp;
        if (majorityOfLastFiveSamplesWereTrue) {
            this.state = 'SPEAKING';
        } else {
            this.state = 'NOT_SPEAKING';
        }

        if (previousState == 'NOT_SPEAKING' && this.state == 'SPEAKING') {
            realConsole?.log('SPEAKING: adding speech start for participant', this.participantId);
            dominantSpeakerManager.addSpeechIntervalStart(firstOfLastFiveSamplesTimestamp, this.participantId);
            if (window.initialData.recordParticipantSpeechStartStopEvents)
                this.sendSpeechStartStopEvent(this.participantId, true, firstOfLastFiveSamplesTimestamp);
        } else if (previousState == 'SPEAKING' && this.state == 'NOT_SPEAKING') {
            realConsole?.log('NOT_SPEAKING: adding speech stop for participant', this.participantId);
            dominantSpeakerManager.addSpeechIntervalEnd(firstOfLastFiveSamplesTimestamp - 100, this.participantId);
            if (window.initialData.recordParticipantSpeechStartStopEvents)
                this.sendSpeechStartStopEvent(this.participantId, false, firstOfLastFiveSamplesTimestamp - 100);
        }
    }
}

class ReceiverManager {
    constructor() {
        this.receiverMap = new Map();
        this.participantSpeakingStateMachineMap = new Map();
    }

    startPollingReceivers() {
        window.ws.sendJson({
            type: 'ReceiverManagerUpdate',
            update: "startPollingReceivers"
        });
        setInterval(() => {
            this.pollReceivers();
        }, 100);
    }

    pollReceivers() {
        const speakingParticipantIds = new Set();
        const currentTime = Date.now();

        for (const [receiver, isActive] of this.receiverMap) {
            const contributingSources = receiver.getContributingSources();

            if (contributingSources.length > 0 && !isActive) {
                this.receiverMap.set(receiver, true);
                window.ws?.sendJson({
                    type: 'ReceiverManagerUpdate',
                    update: "setReceiverActive",
                    receiverTrackId: receiver.track?.id
                });
            }

            if (!isActive)
                continue;

            if (receiver.track?.readyState === 'ended') {
                this.receiverMap.set(receiver, false);
                window.ws?.sendJson({
                    type: 'ReceiverManagerUpdate',
                    update: "setReceiverInactive",
                    receiverTrackId: receiver.track?.id
                });
                continue;
            }

            const recentContributingSources = contributingSources.filter(contributingSource => currentTime - contributingSource.timestamp <= 50);
            const receiverSpeakingParticipantIds = window.callManager?.getSpeakingParticipantIds(recentContributingSources) || [];

            for (const speakingParticipantId of receiverSpeakingParticipantIds) {
                speakingParticipantIds.add(speakingParticipantId);
            }

            /*
            {
    "rtpTimestamp": 506968569,
    "source": 414,
    "timestamp": 1759288487277
}
            */
        }

        for (const speakingParticipantId of speakingParticipantIds) {
            if (!this.participantSpeakingStateMachineMap.has(speakingParticipantId)) {
                this.participantSpeakingStateMachineMap.set(speakingParticipantId, new ParticipantSpeakingStateMachine(speakingParticipantId));
            }
        }

        // Now iterate through the participantSpeakingStateMachineMap and update the isSpeaking state for each participant
        for (const [participantId, participantSpeakingStateMachine] of this.participantSpeakingStateMachineMap) {
            participantSpeakingStateMachine.addSample({
                isSpeaking: speakingParticipantIds.has(participantId),
                timestamp: currentTime
            });
        }
    }

    addReceiver(receiver) {
        if (!receiver || this.receiverMap.has(receiver)) return;
        realConsole?.log('ReceiverManager is adding receiver', receiver);
        window.ws?.sendJson({
            type: 'ReceiverManagerUpdate',
            update: "addReceiver",
            receiverTrackId: receiver.track?.id
        });
        this.receiverMap.set(receiver, false);
    }
}

const ws = new WebSocketClient();
window.ws = ws;
const userManager = new UserManager(ws);
window.userManager = userManager;

const chatMessageManager = new ChatMessageManager(ws);
window.chatMessageManager = chatMessageManager;

//const videoTrackManager = new VideoTrackManager(ws);
const virtualStreamToPhysicalStreamMappingManager = new VirtualStreamToPhysicalStreamMappingManager();
const dominantSpeakerManager = new DominantSpeakerManager();

const audioConnectionDiagnosticsManager = new AudioConnectionDiagnosticsManager();
window.audioConnectionDiagnosticsManager = audioConnectionDiagnosticsManager;
audioConnectionDiagnosticsManager.start();

const styleManager = new StyleManager();
window.styleManager = styleManager;

const mixedAudioStreamManager = new MixedAudioStreamManager();
window.mixedAudioStreamManager = mixedAudioStreamManager;

const receiverManager = new ReceiverManager();
window.receiverManager = receiverManager;

const processDominantSpeakerHistoryMessage = (item) => {
    realConsole?.log('processDominantSpeakerHistoryMessage', item);
    const newDominantSpeakerAudioVirtualStreamId = item.history[0];
    dominantSpeakerManager.setDominantSpeakerStreamId(newDominantSpeakerAudioVirtualStreamId);
    realConsole?.log('newDominantSpeakerParticipant', dominantSpeakerManager.getDominantSpeaker());
}

function convertTimestampAudioSentToUnixTimeMs(timestampAudioSent) {
    const fractional_seconds_since_1900 = timestampAudioSent / 10000000;
    const fractional_seconds_since_1970 = fractional_seconds_since_1900 - 2_208_988_800;
    return Math.floor(fractional_seconds_since_1970 * 1000);
}

class UtteranceIdGenerator {
    constructor(generate = () => crypto.randomUUID()) {
      this._activeIds = new Map();  // Map<speakerKey, utteranceId>
      this._generate = generate;    // Injectable for tests
    }
  
    /**
     * @param {string} speakerKey  – any stable identifier for the speaker
     * @param {boolean} isFinal    – true only on the last chunk of an utterance
     * @returns {string}           – the utteranceId to attach to this chunk
     */
    next(speakerKey = 'default', isFinal = false) {
      // Reuse or create
      let id = this._activeIds.get(speakerKey);
      if (!id) {
        id = this._generate();
        // Only keep it around if more chunks are expected
        if (!isFinal) this._activeIds.set(speakerKey, id);
      } else if (isFinal) {
        // Utterance ends: remove from the map after returning the same ID
        this._activeIds.delete(speakerKey);
      }
  
      return id;
    }
  
    /** Optional: free all state (e.g., when a call ends) */
    dispose() {
      this._activeIds.clear();
    }
}

const utteranceIdGenerator = new UtteranceIdGenerator();

const processClosedCaptionData = (item) => {
    realConsole?.log('processClosedCaptionData', item);

    // Stable id reused across all partial/final updates for this utterance.
    const captionId = utteranceIdGenerator.next(item.userId, item.isFinal);

    // Stop adding caption-based intervals for a participant once receiver-based intervals exist.
    if (window.initialData.sendPerParticipantAudio && !dominantSpeakerManager.hasReceiverBasedIntervals(item.userId) && item.timestampAudioSent && item.duration)
    {
        const startMs = convertTimestampAudioSentToUnixTimeMs(item.timestampAudioSent);
        const durationMs = Math.floor(item.duration / 1e4);
        // log that we upserted a caption-based speech interval for participant item.userId
        window.ws?.sendJson({
            type: 'LogUpsertedCaptionBasedSpeechInterval',
            message: `Upserted caption-based speech interval for participant ${item.userId}`
        });
        dominantSpeakerManager.upsertSpeechInterval(captionId, startMs, startMs + durationMs, item.userId);
    }

    window.captionActivityReporter?.captionReceived(item.userId);

    // If we don't need the captions, we can leave.
    if (!window.initialData.collectCaptions)
    {
        return;
    }

    if (!window.ws) {
        return;
    }

    const itemConverted = {
        deviceId: item.userId,
        captionId: captionId,
        text: item.text,
        audioTimestamp: item.timestampAudioSent,
        isFinal: item.isFinal
    };
    
    window.ws.sendClosedCaptionUpdate(itemConverted);
}

const decodeMainChannelData = (data) => {
    const decodedData = new Uint8Array(data);
    for (let i = 0; i < decodedData.length; i++) {
        if (decodedData[i] === 91 || decodedData[i] === 123) { // ASCII code for '[' or '{'
            const candidateJsonString = new TextDecoder().decode(decodedData.slice(i));
            try {
                return JSON.parse(candidateJsonString);
            }
            catch(e) {
                if (e instanceof SyntaxError) {
                    // If JSON parsing fails, continue looking for the next '[' or '{' character
                    // as binary data may contain bytes that coincidentally match these character codes
                    continue;
                }
                realConsole?.error('Failed to parse main channel data:', e);
                return;            
            }        
        }
    }
}

const handleMainChannelEvent = (event) => {
    try {
        const parsedData = decodeMainChannelData(event.data);
        if (!parsedData) {
            realConsole?.error('handleMainChannelEvent: Failed to parse main channel data, returning, data:', event.data);
            return;
        }
        realConsole?.log('handleMainChannelEvent parsedData', parsedData);
        // When you see this parsedData [{"history":[1053,2331],"type":"dsh"}]
        // it corresponds to active speaker
        if (Array.isArray(parsedData)) {
            for (const item of parsedData) {
                // This is a dominant speaker history message
                if (item.type === 'dsh') {
                    processDominantSpeakerHistoryMessage(item);
                }
            }
        }
        else
        {
            if (parsedData.recognitionResults) {
                for(const item of parsedData.recognitionResults) {
                    processClosedCaptionData(item);
                }
            }
        }
    } catch (e) {
        realConsole?.error('handleMainChannelEvent: Failed to parse main channel data:', e);
    }
}

const processSourceRequest = (item) => {
    const sourceId = item?.controlVideoStreaming?.controlInfo?.sourceId;
    const streamMsid = item?.controlVideoStreaming?.controlInfo?.streamMsid;

    if (!sourceId || !streamMsid) {
        return;
    }

    virtualStreamToPhysicalStreamMappingManager.upsertPhysicalClientStreamIdToVirtualStreamIdMapping(streamMsid.toString(), sourceId.toString());
}

const handleMainChannelSend = (data) => {

    try {
        const parsedData = decodeMainChannelData(data);
        if (!parsedData) {
            realConsole?.error('handleMainChannelSend: Failed to parse main channel data, returning, data:', data);
            return;
        }
        realConsole?.log('handleMainChannelSend parsedData', parsedData);  
        // if it is an array
        if (Array.isArray(parsedData)) {
            for (const item of parsedData) {
                // This is a source request. It means the teams client is asking for the server to start serving a source from one of the streams
                // that the server provides to the client
                if (item.type === 'sr') {
                    processSourceRequest(item);
                }
            }
        }
    } catch (e) {
        realConsole?.error('handleMainChannelSend: Failed to parse main channel data:', e);
    }
}

const handleVideoTrack = async (event) => {  
    try {
      // Create processor to get raw frames
      const processor = new MediaStreamTrackProcessor({ track: event.track });
      const generator = new MediaStreamTrackGenerator({ kind: 'video' });
      
      // Add track ended listener
      event.track.addEventListener('ended', () => {
          console.log('Video track ended:', event.track.id);
          //videoTrackManager.deleteVideoTrack(event.track);
      });
      
      // Get readable stream of video frames
      const readable = processor.readable;
      const writable = generator.writable;
  
      const firstStreamId = event.streams[0]?.id;

      console.log('firstStreamId', firstStreamId);
  
      // Check if of the users who are in the meeting and screensharers
      // if any of them have an associated device output with the first stream ID of this video track
      /*
      const isScreenShare = userManager
          .getCurrentUsersInMeetingWhoAreScreenSharing()
          .some(user => firstStreamId && userManager.getDeviceOutput(user.deviceId, DEVICE_OUTPUT_TYPE.VIDEO).streamId === firstStreamId);
      if (firstStreamId) {
          videoTrackManager.upsertVideoTrack(event.track, firstStreamId, isScreenShare);
      }
          */
  
      // Add frame rate control variables
      const targetFPS = 24;
      const frameInterval = 1000 / targetFPS; // milliseconds between frames
      let lastFrameTime = 0;
  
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
  
                  const currentTime = performance.now();
  
                  // Add SSRC logging 
                  // 
                  /*
                  if (event.track.getSettings) {
                      //console.log('Track settings:', event.track.getSettings());
                  }
                  //console.log('Track ID:', event.track.id);
                 
                  if (event.streams && event.streams[0]) {
                      //console.log('Stream ID:', event.streams[0].id);
                      event.streams[0].getTracks().forEach(track => {
                          if (track.getStats) {
                              track.getStats().then(stats => {
                                  stats.forEach(report => {
                                      if (report.type === 'outbound-rtp' || report.type === 'inbound-rtp') {
                                          console.log('RTP Stats (including SSRC):', report);
                                      }
                                  });
                              });
                          }
                      });
                  }*/
  
                  /*
                  if (Math.random() < 0.00025) {
                    //const participant = virtualStreamToPhysicalStreamMappingManager.physicalServerStreamIdToParticipant(firstStreamId);
                    //realConsole?.log('videoframe from stream id', firstStreamId, ' corresponding to participant', participant);
                    //realConsole?.log('frame', frame);
                    //realConsole?.log('handleVideoTrack, randomsample', event);
                  }
                    */
                 // if (Math.random() < 0.02)
                   //realConsole?.log('firstStreamId', firstStreamId, 'streamIdToSend', virtualStreamToPhysicalStreamMappingManager.getVideoStreamIdToSend());
                  
                  if (firstStreamId && firstStreamId === virtualStreamToPhysicalStreamMappingManager.getVideoStreamIdToSend()) {
                      // Check if enough time has passed since the last frame
                      if (currentTime - lastFrameTime >= frameInterval) {
                          // Copy the frame to get access to raw data
                          const rawFrame = new VideoFrame(frame, {
                              format: 'I420'
                          });
  
                          // Get the raw data from the frame
                          const data = new Uint8Array(rawFrame.allocationSize());
                          rawFrame.copyTo(data);
  
                          /*
                          const currentFormat = {
                              width: frame.displayWidth,
                              height: frame.displayHeight,
                              dataSize: data.length,
                              format: rawFrame.format,
                              duration: frame.duration,
                              colorSpace: frame.colorSpace,
                              codedWidth: frame.codedWidth,
                              codedHeight: frame.codedHeight
                          };
                          */
                          // Get current time in microseconds (multiply milliseconds by 1000)
                          const currentTimeMicros = BigInt(Math.floor(currentTime * 1000));
                          ws.sendVideo(currentTimeMicros, firstStreamId, frame.displayWidth, frame.displayHeight, data);
  
                          rawFrame.close();
                          lastFrameTime = currentTime;
                      }
                  }
                  
                  // Always enqueue the frame for the video element
                  controller.enqueue(frame);
              } catch (error) {
                  realConsole?.error('Error processing frame:', error);
                  frame.close();
              }
          },
          flush() {
              realConsole?.log('Transform stream flush called');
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
                      realConsole?.error('Pipeline error:', error);
                  }
              });
      } catch (error) {
          realConsole?.error('Stream pipeline error:', error);
          abortController.abort();
      }
  
    } catch (error) {
        realConsole?.error('Error setting up video interceptor:', error);
    }
  };

  const globalAudioQueueIntervalsSet = new Set();

  const handleAudioTrack = async (event) => {
    // streamId must contain mainAudio in it, which means it's from Teams, not from a voice agent.
    const firstStreamId = event.streams[0]?.id;
    if (!firstStreamId?.includes('mainAudio')) {
        window.ws?.sendJson({
            type: 'AudioTrackNotProcessedForPerParticipantAudio',
            trackId: event.track?.id,
            streams: event.streams?.map(stream => stream?.id),
        });
        return;
    }

    let lastAudioFormat = null;  // Track last seen format
    const audioDataQueue = [];
    const ACTIVE_SPEAKER_LATENCY_MS = window.teamsInitialData.perParticipantAudioUtteranceDelayMs;
    let trackIsNonSilent = false;
    let handleAudioTrackDebugInfo = {
        framesWithoutDominantSpeaker: 0,
        framesWithDominantSpeaker: 0,
        totalFrames: 0,
    };
    let timeSinceLastDebugInfoSend = 0;

    window.receiverManager.addReceiver(event.receiver);
    
    // Start continuous background processing of the audio queue
    const processAudioQueue = () => {
        while (audioDataQueue.length > 0 && 
            Date.now() - audioDataQueue[0].audioArrivalTime >= ACTIVE_SPEAKER_LATENCY_MS) {
            const { audioData, audioArrivalTime } = audioDataQueue.shift();

            // Get the dominant speaker and assume that's who the participant speaking is
            const dominantSpeakerId = dominantSpeakerManager.getSpeakerIdForTimestampMsUsingSpeechIntervals(audioArrivalTime);

            // Send audio data through websocket
            handleAudioTrackDebugInfo.totalFrames++;
            if (dominantSpeakerId) {
                ws.sendPerParticipantAudio(dominantSpeakerId, audioData);
                handleAudioTrackDebugInfo.framesWithDominantSpeaker++;
            }
            else
            {
                handleAudioTrackDebugInfo.framesWithoutDominantSpeaker++;
            }
        }

        if (Date.now() - timeSinceLastDebugInfoSend >= 10000)  {
            timeSinceLastDebugInfoSend = Date.now();
            ws.sendJson({
                type: 'HandleAudioTrackDebugInfo',
                trackId: event.track?.id,
                debugInfo: handleAudioTrackDebugInfo
            });
            handleAudioTrackDebugInfo = {
                framesWithoutDominantSpeaker: 0,
                framesWithDominantSpeaker: 0,
                totalFrames: 0,
            };
        }
    };

    // Set up background processing every 100ms
    const queueProcessingInterval = setInterval(processAudioQueue, 100);
    globalAudioQueueIntervalsSet.add(queueProcessingInterval);
    if (globalAudioQueueIntervalsSet.size > 1) {
        window.ws?.sendJson({
            type: 'MultipleAudioQueuesDetected',
            trackId: event.track?.id,
        });
    }
    
    // Clean up interval when track ends
    event.track.addEventListener('ended', () => {
        clearInterval(queueProcessingInterval);
        console.log('Audio track ended, cleared queue processing interval');
        window.ws?.sendJson({
            type: 'AudioTrackEnded',
            trackId: event.track?.id,
        });
    });
    
    try {
      // Create processor to get raw frames
      const processor = new MediaStreamTrackProcessor({ track: event.track });
      const generator = new MediaStreamTrackGenerator({ kind: 'audio' });
      
      // Get readable stream of audio frames
      const readable = processor.readable;
      const writable = generator.writable;
  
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
  
                  // If the audioData buffer is all zeros, we still want to send it. It's only one mixed audio stream.
                  // It seems to help with the transcription.
                  //if (audioData.every(value => value === 0)) {
                  //    return;
                  //}

                  if (!trackIsNonSilent && audioData.some(value => value !== 0)) {
                    trackIsNonSilent = true;
                    window.ws?.sendJson({
                        type: 'WebRTCTrackIsNonSilent',
                        trackId: event.track?.id,
                    });
                  }

                  // Don't bother sending unless we've gotten some non-silent audio data in this track.
                  if (!trackIsNonSilent) {
                    return;
                  }

                  // If we have multiple audio queues, we hit multiple audioTracks, so we're in an irregular state. Filter out non-zero audio data.
                  if (globalAudioQueueIntervalsSet.size > 1 && !audioData.some(value => value !== 0)) {
                    return;
                  }

                  // Add to queue with timestamp - the background thread will process it
                  audioDataQueue.push({
                    audioArrivalTime: Date.now(),
                    audioData: audioData
                  });

                  // Pass through the original frame
                  controller.enqueue(frame);
              } catch (error) {
                  console.error('Error processing frame:', error);
                  frame.close();
              }
          },
          flush() {
              console.log('Transform stream flush called');
              // Clear the interval when the stream ends
              clearInterval(queueProcessingInterval);
              window.ws?.sendJson({
                type: 'AudioQueueFlush',
                trackId: event.track?.id,
            });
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
                  // Clear the interval on error
                  clearInterval(queueProcessingInterval);
              });
      } catch (error) {
          console.error('Stream pipeline error:', error);
          abortController.abort();
          // Clear the interval on error
          clearInterval(queueProcessingInterval);
          window.ws?.sendJson({
            type: 'AudioQueueError',
            trackId: event.track?.id,
          });
      }
  
    } catch (error) {
        console.error('Error setting up audio interceptor:', error);
        // Clear the interval on error
        clearInterval(queueProcessingInterval);
        window.ws?.sendJson({
            type: 'AudioQueueError',
            trackId: event.track?.id,
        });
    }
  };
  

// LOOK FOR https://api.flightproxy.skype.com/api/v2/cpconv

// LOOK FOR https://teams.live.com/api/chatsvc/consumer/v1/threads?view=msnp24Equivalent&threadIds=19%3Ameeting_Y2U4ZDk5NzgtOWQwYS00YzNjLTg2ODktYmU5MmY2MGEyNzJj%40thread.v2
new RTCInterceptor({
    onPeerConnectionCreate: (peerConnection) => {
        realConsole?.log('New RTCPeerConnection created:', peerConnection);

        // Unique id so downstream consumers can tell which peer connection a
        // given stats/state message belongs to (Teams creates several).
        const peerConnectionId = (crypto?.randomUUID?.() ?? `pc-${Date.now()}-${Math.random().toString(36).slice(2)}`);

        const peerConnectionCreatedAt = performance.now();
        let peerConnectionStateSequence = 0;

        const getDescriptionSummary = (description) => {
            if (!description) {
                return null;
            }

            return {
                type: description.type,
                // Avoid sending the entire SDP unless you specifically need it.
                sdpLength: description.sdp?.length ?? 0,
            };
        };

        // Pull the DTLS/ICE transport state out of getStats() so we can prove,
        // directly from the transport layer, when the DTLS handshake actually
        // completes. connectionState is an aggregate of ICE + DTLS, so when it
        // flips to 'connected' while iceConnectionState was already 'connected',
        // the deciding factor is almost always the DTLS handshake finishing
        // (dtlsState: connecting -> connected). Capturing dtlsState here lets us
        // confirm that transition rather than infer it.
        const getTransportStats = async () => {
            try {
                const stats = await peerConnection.getStats();
                const transports = [];
                const candidatePairsById = new Map();

                stats.forEach((report) => {
                    if (report.type === 'candidate-pair') {
                        candidatePairsById.set(report.id, report);
                    }
                });

                stats.forEach((report) => {
                    if (report.type !== 'transport') {
                        return;
                    }

                    const selectedPair =
                        report.selectedCandidatePairId != null
                            ? candidatePairsById.get(
                                  report.selectedCandidatePairId
                              )
                            : null;

                    transports.push({
                        // The two fields that actually prove the handshake:
                        // dtlsState transitions connecting -> connected when the
                        // DTLS handshake finishes; iceState should already be
                        // 'connected' before that happens.
                        dtlsState: report.dtlsState,
                        iceState: report.iceState,

                        // Extra context that only exists once DTLS negotiates.
                        dtlsRole: report.dtlsRole,
                        dtlsCipher: report.dtlsCipher,
                        srtpCipher: report.srtpCipher,
                        tlsVersion: report.tlsVersion,

                        selectedCandidatePairId: report.selectedCandidatePairId,
                        selectedCandidatePair: selectedPair
                            ? {
                                  state: selectedPair.state,
                                  nominated: selectedPair.nominated,
                                  currentRoundTripTime:
                                      selectedPair.currentRoundTripTime,
                              }
                            : null,
                    });
                });

                return transports;
            } catch (error) {
                realConsole?.log('getTransportStats error', error);
                return { error: error?.message ?? String(error) };
            }
        };

        const sendPeerConnectionState = async (eventName) => {
            // Capture the synchronous state first so it reflects the exact moment
            // the event fired, before we await the (async) transport stats.
            const snapshot = {
                type: 'WebRTCPeerConnectionStateChanged',
                peerConnectionId,
                eventName,
                sequence: ++peerConnectionStateSequence,
                elapsedMsSincePeerConnectionCreated: Math.round(
                    performance.now() - peerConnectionCreatedAt
                ),

                connectionState: peerConnection.connectionState,
                iceConnectionState: peerConnection.iceConnectionState,
                iceGatheringState: peerConnection.iceGatheringState,
                signalingState: peerConnection.signalingState,

                localDescription: getDescriptionSummary(
                    peerConnection.localDescription
                ),
                remoteDescription: getDescriptionSummary(
                    peerConnection.remoteDescription
                ),
                currentLocalDescription: getDescriptionSummary(
                    peerConnection.currentLocalDescription
                ),
                currentRemoteDescription: getDescriptionSummary(
                    peerConnection.currentRemoteDescription
                ),
                pendingLocalDescription: getDescriptionSummary(
                    peerConnection.pendingLocalDescription
                ),
                pendingRemoteDescription: getDescriptionSummary(
                    peerConnection.pendingRemoteDescription
                ),
            };

            // transports[].dtlsState is what lets you distinguish a DTLS-driven
            // connectionState change (dtlsState connecting -> connected) from an
            // ICE-driven one. This is the direct proof of the DTLS handshake.
            snapshot.transports = await getTransportStats();

            window.ws?.sendJson(snapshot);
        };

        // Initial snapshot.
        sendPeerConnectionState('created');

        const peerConnectionStateEventNames = [
            'connectionstatechange',
            'iceconnectionstatechange',
            'icegatheringstatechange',
            'signalingstatechange',
            'negotiationneeded',
        ];

        for (const eventName of peerConnectionStateEventNames) {
            peerConnection.addEventListener(eventName, () => {
                sendPeerConnectionState(eventName);

                if (
                    eventName === 'connectionstatechange' &&
                    (
                        peerConnection.connectionState === 'closed' ||
                        peerConnection.connectionState === 'failed'
                    )
                ) {
                    clearInterval(receivePathStatsInterval);
                }
            });
        }

        peerConnection.addEventListener('datachannel', (event) => {
            realConsole?.log('datachannel', event);
            realConsole?.log('datachannel label', event.channel.label);

            if (event.channel.label === "collections") {               
                event.channel.addEventListener("message", (messageEvent) => {
                    console.log('RAWcollectionsevent', messageEvent);
                    handleCollectionEvent(messageEvent);
                });
            }
        });

        peerConnection.addEventListener('track', (event) => {
            console.log('New track:', {
                trackId: event.track?.id,
                trackKind: event.track?.kind,
                streams: event.streams,
            });
            window.ws?.sendJson({
                type: 'WebRTCTrackStarted',
                trackId: event.track?.id,
                trackKind: event.track?.kind,
                streams: event.streams?.map(stream => stream?.id),
            });
            // We need to capture every audio track in the meeting,
            // but we don't need to do anything with the video tracks
            if (event.track?.kind === 'audio') {
                window.mixedAudioStreamManager?.addAudioTrackFromTrackEvent(event);
                if (window.initialData.sendPerParticipantAudio) {
                    handleAudioTrack(event);
                }
                else if (window.initialData.recordParticipantSpeechStartStopEvents) {
                    // If we are not recording per participant audio but we need speech start events, then we only need to track the receiver.
                    window.receiverManager?.addReceiver(event.receiver);
                }
            }
            if (event.track?.kind === 'video') {
                window.styleManager.addVideoTrack(event);
                if (window.initialData.sendPerParticipantVideo) {
                    handleVideoTrackForRealTimePerParticipantVideo(event);
                }
            }
        });

        /*
        We are no longer setting up per-frame MediaStreamTrackProcessor's because it taxes the CPU too much
        For now, we are just using the ScreenAndAudioRecorder to record the video stream
        but we're keeping this code around for reference
        peerConnection.addEventListener('track', (event) => {
            // Log the track and its associated streams

            if (event.track.kind === 'audio') {
                realConsole?.log('got audio track');
                realConsole?.log(event);
                try {
                    handleAudioTrack(event);
                } catch (e) {
                    realConsole?.log('Error handling audio track:', e);
                }
            }
            if (event.track.kind === 'video') {
                realConsole?.log('got video track');
                realConsole?.log(event);
                try {
                    handleVideoTrack(event);
                } catch (e) {
                    realConsole?.log('Error handling video track:', e);
                }
            }
        });
        */

        peerConnection.addEventListener('connectionstatechange', (event) => {
            realConsole?.log('connectionstatechange', event);
        });
        


        // This is called when the browser detects that the SDP has changed
        peerConnection.addEventListener('negotiationneeded', (event) => {
            realConsole?.log('negotiationneeded', event);
        });

        peerConnection.addEventListener('onnegotiationneeded', (event) => {
            realConsole?.log('onnegotiationneeded', event);
        });

        // Log the signaling state changes
        peerConnection.addEventListener('signalingstatechange', () => {
            console.log('Signaling State:', peerConnection.signalingState);
        });

        // Log the SDP being exchanged
        const originalSetLocalDescription = peerConnection.setLocalDescription;
        peerConnection.setLocalDescription = function(description) {
            realConsole?.log('Local SDP:', description);
            return originalSetLocalDescription.apply(this, arguments);
        };

        const originalSetRemoteDescription = peerConnection.setRemoteDescription;
        peerConnection.setRemoteDescription = function(description) {
            realConsole?.log('Remote SDP:', description);
            return originalSetRemoteDescription.apply(this, arguments);
        };

        // Log ICE candidates
        peerConnection.addEventListener('icecandidate', (event) => {
            if (event.candidate) {
                //console.log('ICE Candidate:', event.candidate);
            }
        });

        // Periodically collect and report WebRTC receive-path stats for this peer connection
        const collectReceivePathStats = async (pc) => {
            // close() does not fire connectionstatechange, so guard here to stop
            // reporting (and leaking the interval) once the PC is gone.
            if (pc.connectionState === 'closed' || pc.connectionState === 'failed') {
                window.ws?.sendJson({
                    type: 'WebRTCConnectionStateChanged',
                    peerConnectionId,
                    connectionState: pc.connectionState,
                });
                clearInterval(receivePathStatsInterval);
                return;
            }
            try {
                const stats = await pc.getStats();

                let selectedPair;
                let localCandidate;
                let remoteCandidate;
                const inboundAudio = [];
                const inboundVideo = [];
                const dataChannels = [];
                const transports = [];

                for (const report of stats.values()) {
                    if (report.type === 'transport') {
                        transports.push({
                            id: report.id,
                            dtlsState: report.dtlsState,
                            iceState: report.iceState,
                            iceRole: report.iceRole,
                            selectedCandidatePairId: report.selectedCandidatePairId,
                            bytesSent: report.bytesSent,
                            bytesReceived: report.bytesReceived,
                            packetsSent: report.packetsSent,
                            packetsReceived: report.packetsReceived,
                        });
                    }

                    if (report.type === "candidate-pair" && report.selected) {
                        selectedPair = report;
                    }

                    if (report.type === "local-candidate") {
                        localCandidate ??= report;
                    }

                    if (report.type === "remote-candidate") {
                        remoteCandidate ??= report;
                    }

                    if (report.type === "inbound-rtp" && report.kind === "audio") {
                        const codec = stats.get(report.codecId);
                        inboundAudio.push({
                            ssrc: report.ssrc,
                            bytesReceived: report.bytesReceived,
                            packetsReceived: report.packetsReceived,
                            packetsLost: report.packetsLost,
                            jitter: report.jitter,
                            // Teams' proprietary codecs show up as audio/L16:
                            // 109 = SATIN, 113 = MUCHv2, 96 = MUCHv3.
                            codec: codec?.mimeType,
                            payloadType: codec?.payloadType,
                            totalSamplesReceived: report.totalSamplesReceived,
                            totalAudioEnergy: report.totalAudioEnergy,
                        });
                    }

                    if (report.type === "inbound-rtp" && report.kind === "video") {
                        inboundVideo.push({
                            ssrc: report.ssrc,
                            bytesReceived: report.bytesReceived,
                            packetsReceived: report.packetsReceived,
                            packetsLost: report.packetsLost,
                            jitter: report.jitter,
                            framesReceived: report.framesReceived,
                            framesDecoded: report.framesDecoded,
                            framesDropped: report.framesDropped,
                            frameWidth: report.frameWidth,
                            frameHeight: report.frameHeight,
                            framesPerSecond: report.framesPerSecond,
                        });
                    }

                    if (report.type === "data-channel") {
                        dataChannels.push({
                            label: report.label,
                            state: report.state,
                            messagesReceived: report.messagesReceived,
                            bytesReceived: report.bytesReceived,
                            messagesSent: report.messagesSent,
                        });
                    }
                }

                window.ws?.sendJson({
                    type: "WebRTCReceivePathStats",
                    peerConnectionId,

                    connectionState: pc.connectionState,
                    iceConnectionState: pc.iceConnectionState,
                    iceGatheringState: pc.iceGatheringState,
                    signalingState: pc.signalingState,

                    hasLocalDescription: !!pc.localDescription,
                    hasRemoteDescription: !!pc.remoteDescription,

                    currentLocalDescriptionType:
                        pc.currentLocalDescription?.type ?? null,
                    currentRemoteDescriptionType:
                        pc.currentRemoteDescription?.type ?? null,
                    pendingLocalDescriptionType:
                        pc.pendingLocalDescription?.type ?? null,
                    pendingRemoteDescriptionType:
                        pc.pendingRemoteDescription?.type ?? null,

                    selectedPair: selectedPair && {
                        state: selectedPair.state,
                        nominated: selectedPair.nominated,
                        bytesSent: selectedPair.bytesSent,
                        bytesReceived: selectedPair.bytesReceived,
                        currentRoundTripTime: selectedPair.currentRoundTripTime,
                        localCandidateId: selectedPair.localCandidateId,
                        remoteCandidateId: selectedPair.remoteCandidateId,
                    },
                    localCandidate: localCandidate && {
                        candidateType: localCandidate.candidateType,
                        protocol: localCandidate.protocol,
                        address: localCandidate.address,
                        port: localCandidate.port,
                    },
                    remoteCandidate: remoteCandidate && {
                        candidateType: remoteCandidate.candidateType,
                        protocol: remoteCandidate.protocol,
                        address: remoteCandidate.address,
                        port: remoteCandidate.port,
                    },
                    transports,
                    inboundAudio,
                    inboundVideo,
                    dataChannels,
                });
            } catch (error) {
                window.ws?.sendJson({
                    type: "WebRTCReceivePathStatsError",
                    peerConnectionId,
                    error: error?.message ?? String(error),
                });
            }
        };

        const receivePathStatsInterval = setInterval(() => {
            collectReceivePathStats(peerConnection);
        }, 60000);
    },
    onDataChannelCreate: (dataChannel, peerConnection) => {
        realConsole?.log('New DataChannel created:', dataChannel);
        realConsole?.log('On PeerConnection:', peerConnection);
        realConsole?.log('Channel label:', dataChannel.label);
        realConsole?.log('Channel keys:', typeof dataChannel);

        //if (dataChannel.label === 'collections') {
          //  dataChannel.addEventListener("message", (event) => {
         //       console.log('collectionsevent', event)
        //    });
        //}


      if (dataChannel.label === 'main-channel') {
        dataChannel.addEventListener("message", (mainChannelEvent) => {
            handleMainChannelEvent(mainChannelEvent);
        });
      }
    },
    onDataChannelSend: ({channel, data, peerConnection}) => {
        if (channel.label === 'main-channel') {
            handleMainChannelSend(data);
        }
        
        
        /*
        realConsole?.log('DataChannel send intercepted:', {
            channelLabel: channel.label,
            data: data,
            readyState: channel.readyState
        });*/

        // It looks like it sends a payload like this:
        /*
            [{"type":"sr","controlVideoStreaming":{"sequenceNumber":11,"controlInfo":{"sourceId":1267,"streamMsid":1694,"fmtParams":[{"max-fs":920,"max-mbps":33750,"max-fps":3000,"profile-level-id":"64001f"}]}}}]

            The streamMsid corresponds to the streamId in the streamIdToSSRCMapping object. We can use it to get the actual stream's id by putting it through the mapping and getting the ssrc.
            The sourceId corresponds to sourceId of the participant that you get from the roster update event.
            Annoyingly complicated, but it seems to work.



        */
    }
});

function addClickRipple() {
    document.addEventListener('click', function(e) {
      const ripple = document.createElement('div');
      
      // Apply styles directly to the element
      ripple.style.position = 'fixed';
      ripple.style.borderRadius = '50%';
      ripple.style.width = '20px';
      ripple.style.height = '20px';
      ripple.style.marginLeft = '-10px';
      ripple.style.marginTop = '-10px';
      ripple.style.background = 'red';
      ripple.style.opacity = '0';
      ripple.style.pointerEvents = 'none';
      ripple.style.transform = 'scale(0)';
      ripple.style.transition = 'transform 0.3s, opacity 0.3s';
      ripple.style.zIndex = '9999999';
      
      ripple.style.left = e.pageX + 'px';
      ripple.style.top = e.pageY + 'px';
      document.body.appendChild(ripple);
  
      // Force reflow so CSS transition will play
      getComputedStyle(ripple).transform;
      
      // Animate
      ripple.style.transform = 'scale(3)';
      ripple.style.opacity = '0.7';
  
      // Remove after animation
      setTimeout(() => {
        ripple.remove();
      }, 300);
    }, true);
}

if (window.initialData.addClickRipple) {
    addClickRipple();
}



const mediaControlCameraButtonIds = ["video-button"]
const mediaControlMicButtonIds = ["microphone-button", "mic-button"]
const mediaControlScreenshareButtonIds = ["screenshare-button", "share-button"]

// Teams uses different element ids for these controls depending on the client version,
// so match on any of the known ids combined with the aria-label.
function mediaControlSelector(ids, ariaLabel, tagName) {
    return ids.map(id => `${tagName}[id="${id}"][aria-label="${ariaLabel}"]`).join(", ");
}

async function turnOnCamera() {
    // Click camera button to turn it on
    let cameraButton = null;
    const numAttempts = 30;
    for (let i = 0; i < numAttempts; i++) {
        cameraButton = document.querySelector(mediaControlSelector(mediaControlCameraButtonIds, "Turn camera on", "button")) || document.querySelector(mediaControlSelector(mediaControlCameraButtonIds, "Turn camera on", "div"));
        if (cameraButton) {
            break;
        }
        window.ws?.sendJson({
            type: 'Error',
            message: 'Camera button not found in turnOnCamera, but will try again'
        });
        await new Promise(resolve => setTimeout(resolve, 100));
    }
    
    if (cameraButton) {
        console.log("Clicking the camera button to turn it on");
        cameraButton.click();
    } else {
        console.log("Camera button not found");
        window.ws?.sendJson({
            type: 'Error',
            message: 'Camera button not found in turnOnCamera'
        });
    }
}

function turnOnMic() {
    // Click microphone button to turn it on
    const microphoneButton = document.querySelector(mediaControlSelector(mediaControlMicButtonIds, "Unmute mic", "button"));
    if (microphoneButton) {
        console.log("Clicking the microphone button to turn it on");
        microphoneButton.click();
    }
}

function turnOffMic() {
    // Click microphone button to turn it on
    const microphoneButton = document.querySelector(mediaControlSelector(mediaControlMicButtonIds, "Mute mic", "button"));
    if (microphoneButton) {
        console.log("Clicking the microphone button to turn it off");
        microphoneButton.click();
    }
}

function turnOffCamera() {
    // Click camera button to turn it off
    const cameraButton = document.querySelector(mediaControlSelector(mediaControlCameraButtonIds, "Turn camera off", "button"));
    if (cameraButton) {
        console.log("Clicking the camera button to turn it off");
        cameraButton.click();
    } else {
        console.log("Camera off button not found");
    }
}

const turnOnMicArialLabel = "Unmute mic"
const turnOffMicArialLabel = "Turn off microphone"
const turnOffScreenshareAriaLabel = "Stop sharing"

function turnOnScreenshare() {
    // Click screenshare button to turn it on
    const screenshareButton = document.querySelector(mediaControlScreenshareButtonIds.map(id => `button[id="${id}"]`).join(", "));
    if (screenshareButton) {
        console.log("Clicking the screenshare button to turn it on");
        screenshareButton.click();
    } else {
        console.log("Screenshare button not found");
        window.ws.sendJson({
            turnOnScreenshareError: "Screenshare button not found in turnOnScreenshare"
        });
    }
}

function turnOffScreenshare() {
    // Click screenshare button to turn it off
    const screenshareButton = document.querySelector(mediaControlSelector(mediaControlScreenshareButtonIds, turnOffScreenshareAriaLabel, "button"));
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
});

window.botOutputManager = botOutputManager;

(function () {
    const _bind = Function.prototype.bind;
    Function.prototype.bind = function (thisArg, ...args) {
        if (this.name === 'onMessageReceived') {
            const bound = _bind.apply(this, [thisArg, ...args]);
            return function (...callArgs) {
                const eventData = callArgs[0];
                if (eventData?.data?.chatServiceBatchEvent)
                {
                    const batchEvents = eventData.data.chatServiceBatchEvent;
                    if (Array.isArray(batchEvents))
                    {
                        for (const event of batchEvents) 
                        {
                            if (event?.message)
                            {
                                const threadId = window.callManager?.getThreadId();
                                const convIdFromEvent = event.convId ?? event.message?.conversationId;
                                if (!threadId || (convIdFromEvent !== threadId))
                                {
                                    window.ws?.sendJson({
                                        type: 'ChatMessageHadWrongThreadId',
                                        message: event,
                                        expectedThreadId: threadId,
                                    });
                                    continue;
                                }

                                realConsole?.log('chatMessage', event.message);
                                window.chatMessageManager?.handleChatMessage(event.message);
                            }
                        }
                    }
                }
                return bound.apply(this, callArgs);
            };
        }
        return _bind.apply(this, [thisArg, ...args]);
    };
})();

// Sends chat messages through the Teams Apollo client instead of typing into the chat input.
(function () {
    let cachedApolloClient = null;

    const isApolloClient = (c) => c && typeof c.mutate === "function" && c.cache && c.link;
    const clientFromProps = (p) => (isApolloClient(p?.client) ? p.client : isApolloClient(p?.value?.client) ? p.value.client : null);
    const getFiber = (el) => {
        const key = el && Object.keys(el).find((k) => k.startsWith("__reactFiber$"));
        return key ? el[key] : null;
    };

    function nearestApolloClient(el) {
        for (let f = getFiber(el); f; f = f.return) {
            const client = clientFromProps(f.memoizedProps);
            if (client) return client;
        }
        return null;
    }

    // Walk up the React fiber tree to find <ApolloProvider client=...>.
    // Signed-in meetings have more than one client, so prefer the one the chat panel itself uses.
    function findApolloClient() {
        const chatInputClient = nearestApolloClient(document.querySelector('[aria-label="Type a message"], [placeholder="Type a message"]'));
        if (chatInputClient) {
            cachedApolloClient = chatInputClient;
            return cachedApolloClient;
        }
        if (isApolloClient(cachedApolloClient)) return cachedApolloClient;
        for (const el of document.querySelectorAll("body *")) {
            const client = nearestApolloClient(el);
            if (client) {
                cachedApolloClient = client;
                return cachedApolloClient;
            }
        }
        return null;
    }

    // Equivalent to:
    //   mutation sendMessage($convId:ID!,$message:SendMessageInput!,$action:SendMessageAction!)
    //     { sendMessage(convId:$convId,message:$message,action:$action) { id } }
    // Built by hand so we don't need the bundle's gql() function.
    const name = (value) => ({ kind: "Name", value });
    const variable = (n) => ({ kind: "Variable", name: name(n) });
    const SEND_MESSAGE = {
        kind: "Document",
        definitions: [{
            kind: "OperationDefinition",
            operation: "mutation",
            name: name("sendMessage"),
            directives: [],
            variableDefinitions: [["convId", "ID"], ["message", "SendMessageInput"], ["action", "SendMessageAction"]].map(
                ([n, t]) => ({
                    kind: "VariableDefinition",
                    variable: variable(n),
                    type: { kind: "NonNullType", type: { kind: "NamedType", name: name(t) } },
                    directives: [],
                })
            ),
            selectionSet: {
                kind: "SelectionSet",
                selections: [{
                    kind: "Field",
                    name: name("sendMessage"),
                    arguments: ["convId", "message", "action"].map((n) => ({ kind: "Argument", name: name(n), value: variable(n) })),
                    directives: [],
                    selectionSet: {
                        kind: "SelectionSet",
                        selections: [{ kind: "Field", name: name("id"), arguments: [], directives: [] }],
                    },
                }],
            },
        }],
    };

    // Teams' clientMessageId is a 19-digit random numeric string; keep it in [1e18, 9e18) so it always fits in a signed int64.
    const generateClientMessageId = () =>
        String(crypto.getRandomValues(new BigUint64Array(1))[0] % 8000000000000000000n + 1000000000000000000n);

    // html=true sends messageType "RichText/Html" (content should be HTML, e.g. "<p>hi</p>").
    // convId defaults to the meeting chat thread, e.g. "19:meeting_XXXX@thread.v2".
    window.sendTeamsChatMessage = async function (content, { html = false, convId, replyChainId } = {}) {
        const resolvedConvId = convId ?? window.callManager?.getThreadId();
        if (!resolvedConvId) throw new Error("Meeting chat thread id not found");

        const client = findApolloClient();
        if (!client) throw new Error("Apollo client not found");

        return client.mutate({
            mutation: SEND_MESSAGE,
            variables: {
                convId: resolvedConvId,
                action: "Create",
                message: {
                    content,
                    messageType: html ? "RichText/Html" : "Text",
                    clientMessageId: generateClientMessageId(),
                    ...(replyChainId ? { replyChainId } : {}),
                },
            },
        });
    };
})();

class ConnectionStateManager {
    constructor() {
        this.didMeetingEndButShouldRetryJoin = false;
        // Set to false by the python side once it stops polling getDidMeetingEndButShouldRetryJoin
        this.canRetryJoinOnMeetingEnd = true;
    }

    getDidMeetingEndButShouldRetryJoin() {
        return this.didMeetingEndButShouldRetryJoin;
    }

    setDidMeetingEndButShouldRetryJoin(didMeetingEndButShouldRetryJoin) {
        this.didMeetingEndButShouldRetryJoin = didMeetingEndButShouldRetryJoin;
    }

    getCanRetryJoinOnMeetingEnd() {
        return this.canRetryJoinOnMeetingEnd;
    }

    disableRetryJoinOnMeetingEnd() {
        this.canRetryJoinOnMeetingEnd = false;
    }
}

class CallManager {
    constructor() {
        this.activeCall = null;
        this.closedCaptionLanguageInterval = null;
        this.closedCaptionLanguage = null;
        this.watchClosedCaptionsStatusInterval = null;
        this.lobbyParticipantSpeakingTicker = 0;
    }

    setActiveCall() {
        if (this.activeCall) {
            return;
        }

        if (window.callingDebug?.observableCall) {
            this.activeCall = window.callingDebug.observableCall;
        }

        if (window.msteamscalling?.deref)
        {
            const microsoftCalling = window.msteamscalling.deref();
            if (microsoftCalling?.callingService?.getActiveCall) {
                const call = microsoftCalling.callingService.getActiveCall();
                if (call) {
                    this.activeCall = call;
                }
            }
        }
    }

    getThreadId() {
        this.setActiveCall();
        if (!this.activeCall) {
            return;
        }

        return this.activeCall.threadId;
    }

    getCallId() {
        this.setActiveCall();
        if (!this.activeCall) {
            return;
        }

        return this.activeCall._callId;
    }

    getCallState() {
        this.setActiveCall();
        if (!this.activeCall) {
            return;
        }

        // Call states:
        // 0 - None
        // 1 - Notified
        // 2 - Connecting
        // 3 - Connected
        // 4 - LocalHold
        // 5 - RemoteHold
        // 6 - Disconnecting
        // 7 - Disconnected
        // 8 - Observing
        // 9 - EarlyMedia
        // 10 - InLobby
        // 11 - Preheating
        // 12 - Preheated
        // 13 - Staging
        // 14 - NegotiatingEncryption
        // 15 - NegotiatingEncryptionLobby

        return this.activeCall.state;
    }

    getCurrentUserId() {
        this.setActiveCall();
        if (!this.activeCall) {
            return;
        }

        return this.activeCall.callerMri;
        // We're using callerMri because it includes the 8: prefix. If callerMri stops working, we can easily use the thing below.
        // return this.activeCall.currentUserSkypeIdentity?.id;
    }

    async disableIncomingVideoForSignedInUser(steps) {
        this.setActiveCall();
        if (!this.activeCall) {
            steps.push('signed-in user method: no active call');
            return false;
        }

        if (!window.msteamscalling?.deref) {
            steps.push('signed-in user method: window.msteamscalling.deref not available');
            return false;
        }

        const microsoftCalling = window.msteamscalling.deref();
        const callTogglingService = microsoftCalling?.callTogglingService;
        if (!callTogglingService) {
            steps.push('signed-in user method: callTogglingService not available');
            return false;
        }

        const call = this.activeCall;

        const initialIsIncomingVideoOn = callTogglingService.isIncomingVideoOn(call);
        if (!initialIsIncomingVideoOn) {
            steps.push('signed-in user method: incoming video already off (isIncomingVideoOn returned ' + String(initialIsIncomingVideoOn) + ')');
            return true;
        }

        callTogglingService.toggleIncomingVideo(call);
        steps.push('signed-in user method: called toggleIncomingVideo');

        const startedAt = Date.now();
        const deadline = startedAt + 5000;
        let lastIsIncomingVideoOn;
        while (Date.now() < deadline) {
            await new Promise(resolve => setTimeout(resolve, 250));
            lastIsIncomingVideoOn = callTogglingService.isIncomingVideoOn(call);
            if (!lastIsIncomingVideoOn) {
                steps.push('signed-in user method: verified incoming video off after ' + (Date.now() - startedAt) + 'ms (isIncomingVideoOn returned ' + String(lastIsIncomingVideoOn) + ')');
                return true;
            }
        }

        steps.push('signed-in user method: incoming video still on after 5000ms (isIncomingVideoOn returned ' + String(lastIsIncomingVideoOn) + ')');
        return false;
    }

    findCallingScreenLayoutContext() {
        for (const el of document.querySelectorAll('*')) {
            const fiberKey = Object.keys(el).find(k => k.startsWith('__reactFiber$'));
            if (!fiberKey) continue;
            for (let fiber = el[fiberKey]; fiber; fiber = fiber.return) {
                const value = fiber.memoizedProps?.value;
                if (value && typeof value.updateCallingScreenLayout === 'function' && value.callingScreenLayout)
                    return value;
            }
        }
        return null;
    }

    async disableIncomingVideoForAnonymousUser(steps) {
        const ctx = this.findCallingScreenLayoutContext();
        if (!ctx) {
            steps.push('anonymous user method: callingScreenLayout context not found');
            return false;
        }

        if (ctx.callingScreenLayout.isIncomingVideoOn === false) {
            steps.push('anonymous user method: incoming video already off');
            return true;
        }

        await ctx.updateCallingScreenLayout({ isIncomingVideoOn: false });
        steps.push('anonymous user method: called updateCallingScreenLayout({ isIncomingVideoOn: false })');

        // The context value is replaced on re-render, so look it up again on each poll.
        const startedAt = Date.now();
        const deadline = startedAt + 5000;
        while (Date.now() < deadline) {
            await new Promise(resolve => setTimeout(resolve, 250));
            if (this.findCallingScreenLayoutContext()?.callingScreenLayout?.isIncomingVideoOn === false) {
                steps.push('anonymous user method: verified incoming video off after ' + (Date.now() - startedAt) + 'ms');
                return true;
            }
        }

        steps.push('anonymous user method: incoming video still on after 5000ms');
        return false;
    }

    async disableIncomingVideo() {
        const out = { ok: false, steps: [] };

        try {
            this.setActiveCall();
            if (!this.activeCall) {
                out.error = 'no active call';
                return out;
            }

            try {
                if (await this.disableIncomingVideoForSignedInUser(out.steps)) {
                    out.ok = true;
                    return out;
                }
            } catch (e) {
                out.steps.push('signed-in user method: threw ' + ((e && e.message) ? e.message : String(e)));
            }

            try {
                if (await this.disableIncomingVideoForAnonymousUser(out.steps)) {
                    out.ok = true;
                    return out;
                }
            } catch (e) {
                out.steps.push('anonymous user method: threw ' + ((e && e.message) ? e.message : String(e)));
            }

            out.error = 'all methods failed to disable incoming video';
        } catch (e) {
            out.error = 'disableIncomingVideo threw: ' + ((e && e.message) ? e.message : String(e));
        }

        return out;
    }

    disableVideoEffects() {
        try {
            this.setActiveCall();
            if (!this.activeCall) {
                return false;
            }

            const videoEffectManager = this.activeCall?.mediaAgent?.deviceManager?.effectsManagerInternal?.videoEffectManager;
            if (!videoEffectManager) {
                return false;
            }

            if (!videoEffectManager.__attendeeIsEffectEnabledPatched) {
                Object.defineProperty(videoEffectManager, "isEffectEnabled", {
                    get() {
                        return false;
                    },
                    configurable: true,
                });
                videoEffectManager.__attendeeIsEffectEnabledPatched = true;
            }
            return true;
        } catch (error) {
            return false;
        }
    }

    getUnmutedParticipantIds() {
        this.setActiveCall();
        if (!this.activeCall) {
            return [];
        }
        if (!this.activeCall.participants) {
            return [];
        }
        const unmutedParticipantIds = new Set();
        this.activeCall.participants.forEach(participant => {
            if (participant.isServerMuted === false && participant.displayName) {
                unmutedParticipantIds.add(participant.id);
            }
        });
        return Array.from(unmutedParticipantIds);
    }

    getSpeakingParticipantIds(contributingSources) {
        this.setActiveCall();
        if (!this.activeCall) {
            return [];
        }
        if (!this.activeCall.participants) {
            return [];
        }

        const speakingParticipantIds = new Set();

        this.activeCall.participants.forEach(participant => {
            if (contributingSources.some(contributingSource => participant.hasAudioSource(contributingSource.source)) && participant.id) {
                // Participants in the lobby can't actually be heard, so don't consider them as speaking
                if (participant.state === ParticipantsPoller.lobbyParticipantState) {
                    if (this.lobbyParticipantSpeakingTicker % 300 === 0) {
                        window.ws?.sendJson({
                            type: 'LobbyParticipantDetectedAsSpeakingWarning',
                            participantId: participant.id,
                            participantState: participant.state,
                            count: this.lobbyParticipantSpeakingTicker
                        });
                    }
                    this.lobbyParticipantSpeakingTicker++;
                    return;
                }
                speakingParticipantIds.add(participant.id);
            }
        });

        return speakingParticipantIds;
    }

    getRemoteParticipants() {
        this.setActiveCall();
        if (!this.activeCall) {
            return [];
        }
        return this.activeCall.participants || [];
    }

    getLocalParticipant() {
        this.setActiveCall();
        if (!this.activeCall) {
            return null;
        }
        return this.activeCall.localSignalingParticipant || null;
    }

    enableClosedCaptions() {
        this.setActiveCall();
        if (this.activeCall) {
            this.activeCall.startClosedCaption();
            this.watchClosedCaptionsStatus();
            return true;
        }
        return false;
    }

    // startClosedCaption() returns nothing and does its work asynchronously; failures only show up in the call's captions status.
    watchClosedCaptionsStatus() {
        if (!window.initialData.collectCaptions) {
            return;
        }

        const call = this.activeCall;
        if (this.watchClosedCaptionsStatusInterval) {
            return;
        }

        if (typeof call?.getClosedCaptionStatus !== 'function') {
            window.ws?.sendJson({
                type: 'WatchClosedCaptionsStatus',
                error: 'getClosedCaptionStatus not available'
            });
            return;
        }

        // Values of call.getClosedCaptionStatus()
        const statusStarted = 2;
        const statusFailed = 5;
        const maxAttempts = 4;
        const pollIntervalMs = 1000;
        // startClosedCaption() can leave the status in pending indefinitely, so treat an attempt as failed if it hasn't started by then
        const attemptTimeoutMs = 60000;
        // startClosedCaption() doesn't always reset a leftover failed status, so a failed status is only trusted once it has
        // left failed since the attempt began, or after this long (enough for a background re-add to finish).
        const staleFailedGracePeriodMs = 15000;

        let attempt = 1;
        let attemptStartedAt = Date.now();
        let sawNonFailedSinceAttemptStart = false;

        this.watchClosedCaptionsStatusInterval = setInterval(() => {
            try {
                const status = call.getClosedCaptionStatus();
                const subStatus = call.getClosedCaptionSubStatus?.();
                if (status !== statusFailed) {
                    sawNonFailedSinceAttemptStart = true;
                }

                if (status === statusStarted) {
                    window.ws?.sendJson({
                        type: 'ClosedCaptionsEnabled',
                        attempt: attempt,
                        elapsedMs: Date.now() - attemptStartedAt
                    });
                    this.stopWatchClosedCaptionsStatus();
                    return;
                }

                const attemptElapsedMs = Date.now() - attemptStartedAt;
                const failed = status === statusFailed && (sawNonFailedSinceAttemptStart || attemptElapsedMs > staleFailedGracePeriodMs);
                const timedOut = attemptElapsedMs > attemptTimeoutMs;
                if (!failed && !timedOut) {
                    return;
                }

                const willRetry = attempt < maxAttempts;
                window.ws?.sendJson({
                    type: 'ClosedCaptionsEnableAttemptFailed',
                    attempt: attempt,
                    status: status,
                    subStatus: subStatus,
                    timedOut: timedOut && !failed,
                    runtimeErrors: call.getClosedCaptionsRuntimeError?.() || [],
                    willRetry: willRetry
                });

                if (!willRetry) {
                    this.stopWatchClosedCaptionsStatus();
                    window.ws?.sendJson({
                        type: 'ClosedCaptionStatusChange',
                        change: 'could_not_enable_closed_captions'
                    });
                    return;
                }

                attempt++;
                attemptStartedAt = Date.now();
                sawNonFailedSinceAttemptStart = false;
                call.startClosedCaption();
            } catch (error) {
                window.ws?.sendJson({
                    type: 'WatchClosedCaptionsStatusError',
                    error: error?.message || String(error)
                });
                this.stopWatchClosedCaptionsStatus();
            }
        }, pollIntervalMs);
    }

    stopWatchClosedCaptionsStatus() {
        clearInterval(this.watchClosedCaptionsStatusInterval);
        this.watchClosedCaptionsStatusInterval = null;
    }

    setClosedCaptionsLanguage(language) {
        this.setActiveCall();
        if (this.activeCall) {
            this.closedCaptionLanguage = language;
            this.activeCall.setClosedCaptionsLanguage(this.closedCaptionLanguage);
            // Unfortunately, this is needed for improved reliability.
            // It seems like when the host joins at the same time as the bot, they reset the cc language to the default.
            setTimeout(() => {
                if (this.activeCall) {
                    this.activeCall.setClosedCaptionsLanguage(this.closedCaptionLanguage);
                }
            }, 1000);         
            setTimeout(() => {
                if (this.activeCall) {
                    this.activeCall.setClosedCaptionsLanguage(this.closedCaptionLanguage);
                }
            }, 3000);
            setTimeout(() => {
                if (this.activeCall) {
                    this.activeCall.setClosedCaptionsLanguage(this.closedCaptionLanguage);
                }
            }, 5000);
            setTimeout(() => {
                if (this.activeCall) {
                    this.activeCall.setClosedCaptionsLanguage(this.closedCaptionLanguage);
                    // Set an interval that runs every 60 seconds and makes sure the current closed caption language is equal to the language
                    // This is for debugging purposes

                    // Only do it if the interval is not already set
                    if (this.closedCaptionLanguageInterval)
                        return;
                    // Check every 15 seconds whether the closed caption language is still the desired language
                    // If it is not and we are within the enforcement window, then set the closed caption language to the desired language
                    this.closedCaptionLanguageIntervalStartTime = Date.now();
                    this.closedCaptionLanguageInterval = setInterval(() => {
                        if (this.activeCall && this.activeCall.getClosedCaptionsLanguage) {
                            const currentLanguage = this.activeCall.getClosedCaptionsLanguage();
                            if (currentLanguage !== this.closedCaptionLanguage) {
                                const enforcementTimeoutSeconds = window.teamsInitialData.teamsClosedCaptionsLanguageEnforcementDurationSeconds || 0;
                                const elapsedSeconds = (Date.now() - this.closedCaptionLanguageIntervalStartTime) / 1000;
                                const withinEnforcementWindow = elapsedSeconds < enforcementTimeoutSeconds;

                                window.ws?.sendJson({
                                    type: "closedCaptionsLanguageMismatch",
                                    desiredLanguage: this.closedCaptionLanguage,
                                    currentLanguage: currentLanguage,
                                    elapsedSeconds: elapsedSeconds,
                                    enforcementTimeoutSeconds: enforcementTimeoutSeconds,
                                    willEnforce: withinEnforcementWindow
                                });

                                if (withinEnforcementWindow) {
                                    this.activeCall.setClosedCaptionsLanguage(this.closedCaptionLanguage);
                                }
                            }
                        }
                    }, 15000);
                }
            }, 10000);
            return true;
        }
        return false;
    }
}

class ParticipantsPoller {
    static tickIntervalMs = 200;
    static normalPollIntervalMs = 1000;
    static fastPollIntervalMs = 200;
    static fastPollWindowMs = 1000;
    // Participants in this state are waiting in the lobby and have not joined the meeting yet
    static lobbyParticipantState = 7;

    constructor() {
        this.interval = null;
        this.errorPollingParticipantsTicker = 0;
        this.previousParticipantsChangeKey = null;
        this.lastLogAllParticipantsRawTime = 0;
        this.lastPollParticipantsTime = 0;
        this.fastPollUntilTime = 0;
        this.previousCallId = null;
    }

    start() {
        if (this.interval) {
            return;
        }
        this.interval = setInterval(() => {
            try {
                const now = Date.now();
                const pollIntervalMs = now < this.fastPollUntilTime ? ParticipantsPoller.fastPollIntervalMs : ParticipantsPoller.normalPollIntervalMs;
                if (now - this.lastPollParticipantsTime < pollIntervalMs) {
                    return;
                }
                this.lastPollParticipantsTime = now;
                this.pollParticipants();
            } catch (error) {
                if (this.errorPollingParticipantsTicker % 500 === 0)
                {
                    window.ws?.sendJson({
                        type: 'ErrorPollingParticipants',
                        error: error.message
                    });
                }
                this.errorPollingParticipantsTicker++;
            }
        }, ParticipantsPoller.tickIntervalMs);
    }

    // A roster update means the participant list is probably changing, so poll at the faster
    // rate for a short window to pick up the changes sooner.
    enableFastPolling() {
        this.fastPollUntilTime = Date.now() + ParticipantsPoller.fastPollWindowMs;
    }

    // The callId can change in the middle of a meeting. When it does, tell the python side so it can update its meeting_uuid.
    // This must run before the participants are synced, so that the python side doesn't reject them as a meeting id mismatch.
    // Restricted to bots that are not signed in, until we are confident this is safe for signed in bots.
    detectCallIdChange() {
        if (window.teamsInitialData?.botIsSignedIn) {
            return;
        }

        const currentCallId = window.callManager.getCallId();
        if (!currentCallId) {
            return;
        }

        if (this.previousCallId && this.previousCallId !== currentCallId) {
            window.ws?.sendJson({
                type: 'MeetingIdChange',
                previousMeetingId: this.previousCallId,
                newMeetingId: currentCallId
            });
        }
        this.previousCallId = currentCallId;
    }

    pollParticipants() {
        this.detectCallIdChange();

        let participantsRaw = window.callManager.getRemoteParticipants();
        
        const localParticipantRaw = window.callManager.getLocalParticipant();

        if (localParticipantRaw) {
            // Local participant has different nesting of endpoint details vs remote participants
            participantsRaw = [...participantsRaw, {
                id: localParticipantRaw.id,
                displayName: localParticipantRaw.displayName,
                endpoints: {endpointDetails: localParticipantRaw.endpointDetails},
                meetingRole: localParticipantRaw.meetingRole
            }];
        }

        if (!participantsRaw) {
            return;
        }

        const now = Date.now();
        if (now - this.lastLogAllParticipantsRawTime >= 600 * 1000) {
            this.lastLogAllParticipantsRawTime = now;
            window.ws?.sendJson({
                type: 'AllParticipantsRaw',
                participantsRaw: participantsRaw.slice(0, 100).map(participant => ({
                    id: participant.id,
                    displayName: participant.displayName,
                    state: participant.state,
                }))
            });
        }

        // Filter out participants in the lobby or with no display name. The bot's participant will not be affected
        const participants = participantsRaw.filter(participant =>
            participant.displayName && participant.state !== ParticipantsPoller.lobbyParticipantState
        ).map(participant => {
            return {
                id: participant.id,
                displayName: participant.displayName,
                endpoints: participant.endpoints,
                meetingRole: participant.meetingRole
            };
        });

        const participantsConverted = participants.map(participant => {
            const endpoints = (participant?.endpoints?.endpointDetails || []).map(endpoint => {
                if (!endpoint.endpointId) {
                    return null;
                }

                if (!endpoint.mediaStreams) {
                    return null;
                }

                return [
                    endpoint.endpointId,
                    {
                        call: {
                            mediaStreams: endpoint.mediaStreams
                        }
                    }
                ]
            }).filter(endpoint => endpoint);

            // Transform this funny format of a participant into Teams "standard" format
            return {
                details: {id: participant.id, displayName: participant.displayName},
                meetingRole: participant.meetingRole,
                state: "active",
                endpoints: Object.fromEntries(endpoints),
                callId: window.callManager.getCallId()
            };
        });

        const changeKey = JSON.stringify(participantsConverted.map(p => [
            p.details.id,
            p.details.displayName,
            p.meetingRole,
            Object.entries(p.endpoints).map(([endpointId, e]) =>
                [endpointId, e.call.mediaStreams.map(s => [s.sourceId, s.type, s.direction])]
            )
        ]));
        if (changeKey === this.previousParticipantsChangeKey) {
            return;
        }
        this.previousParticipantsChangeKey = changeKey;

        window.userManager.multipleUsersSynced(participantsConverted);
        for (const participantConverted of participantsConverted) {
            syncVirtualStreamsFromParticipant(participantConverted);
        }
    }
}

class CallStatePoller {
    static pollIntervalMs = 1000;

    constructor() {
        this.interval = null;
        this.errorPollingCallStateTicker = 0;
        this.previousCallState = undefined;
    }

    start() {
        if (this.interval) {
            return;
        }
        this.interval = setInterval(() => {
            try {
                this.pollCallState();
            } catch (error) {
                if (this.errorPollingCallStateTicker % 500 === 0)
                {
                    window.ws?.sendJson({
                        type: 'ErrorPollingCallState',
                        error: error.message
                    });
                }
                this.errorPollingCallStateTicker++;
            }
        }, CallStatePoller.pollIntervalMs);
    }

    pollCallState() {
        const callState = window.callManager.getCallState();
        if (callState === this.previousCallState) {
            return;
        }

        window.ws?.sendJson({
            type: 'CallStateChange',
            previousCallState: this.previousCallState ?? null,
            callState: callState ?? null,
            callId: window.callManager.getCallId() ?? null
        });
        this.previousCallState = callState;

        // 3 = Connected.
        if (callState === 3) {
            window.customAudioCodecConfigOverride.reportAtCallConnected();
        }
    }
}

const callManager = new CallManager();
window.callManager = callManager;

const participantsPoller = new ParticipantsPoller();
window.participantsPoller = participantsPoller;

const callStatePoller = new CallStatePoller();
window.callStatePoller = callStatePoller;

const connectionStateManager = new ConnectionStateManager();
window.connectionStateManager = connectionStateManager;

if (window.teamsInitialData?.shouldLogNetworkRequests) {
    
(function installFetchAndXhrNetworkInterceptor() {
    if (window.__attendeeNetworkInterceptorInstalled) {
      return;
    }
    window.__attendeeNetworkInterceptorInstalled = true;
    
    let enabled = false;
    let interceptorStarted = false;
    let nextRequestId = 1;
  
    function nowMs() {
      return Math.round(performance.timeOrigin + performance.now());
    }
  
    function safeSendJson(payload) {
      try {
        window.ws?.sendJson({
          type: "NetworkRequest",
          ...payload,
        });
      } catch (err) {
        // Never let logging interfere with the page.
      }
    }
  
    function truncateForLog(value, maxChars) {
      if (value == null) {
        return "";
      }
  
      const str = String(value);
      if (str.length <= maxChars) {
        return str;
      }
  
      return str.slice(0, maxChars);
    }
  
    function normalizeFetchUrl(input) {
      try {
        if (typeof input === "string") {
          return input;
        }
  
        if (input instanceof URL) {
          return input.toString();
        }
  
        if (input instanceof Request) {
          return input.url;
        }
  
        return String(input);
      } catch (err) {
        return "<unknown>";
      }
    }
  
    function normalizeFetchMethod(input, init) {
      try {
        if (init?.method) {
          return String(init.method).toUpperCase();
        }
  
        if (input instanceof Request && input.method) {
          return String(input.method).toUpperCase();
        }
  
        return "GET";
      } catch (err) {
        return "GET";
      }
    }
  
    async function readResponsePreview(response, maxChars) {
      try {
        const clone = response.clone();
  
        // Use streaming when available so we do not need to buffer an entire large response.
        if (clone.body?.getReader) {
          const reader = clone.body.getReader();
          const decoder = new TextDecoder("utf-8", { fatal: false });
  
          let preview = "";
          while (preview.length < maxChars) {
            const { value, done } = await reader.read();
            if (done) {
              break;
            }
  
            preview += decoder.decode(value, { stream: true });
          }
  
          try {
            await reader.cancel();
          } catch (err) {}
  
          preview += decoder.decode();
          return truncateForLog(preview, maxChars);
        }
  
        // Fallback for older browsers / weird Response objects.
        return truncateForLog(await clone.text(), maxChars);
      } catch (err) {
        return `<response body unavailable: ${err?.name || "Error"}: ${err?.message || String(err)}>`;
      }
    }
  
    window.startInterceptingFetchAndXhrRequests = function startInterceptingFetchAndXhrRequests(options = {}) {
      if (interceptorStarted) {
        return;
      }
        
      interceptorStarted = true;
      enabled = true;
  
      const originalFetch = window.fetch;
      const originalXhrOpen = XMLHttpRequest.prototype.open;
      const originalXhrSend = XMLHttpRequest.prototype.send;
      const originalXhrSetRequestHeader = XMLHttpRequest.prototype.setRequestHeader;

      const maxResponseChars = Number.isFinite(options.maxResponseChars)
        ? options.maxResponseChars
        : 500;
  
      safeSendJson({
        event: "network_interceptor_started",
        timestampMs: nowMs(),
        maxResponseChars,
      });
  
      window.fetch = function interceptedFetch(input, init) {
        if (!enabled) {
          return originalFetch.apply(this, arguments);
        }
  
        const requestId = nextRequestId++;
        const startedAtMs = nowMs();
        const url = normalizeFetchUrl(input);
        const method = normalizeFetchMethod(input, init);
  
        let fetchPromise;
        try {
          fetchPromise = originalFetch.apply(this, arguments);
        } catch (err) {
          safeSendJson({
            event: "request_failed",
            requestId,
            requestType: "fetch",
            method,
            url,
            startedAtMs,
            finishedAtMs: nowMs(),
            errorName: err?.name,
            errorMessage: err?.message || String(err),
          });
          throw err;
        }
  
        return fetchPromise.then(
          (response) => {
            const finishedAtMs = nowMs();
  
            // Do this async and do not delay the page's fetch caller.
            readResponsePreview(response, maxResponseChars).then((responsePreview) => {
              safeSendJson({
                event: "request_finished",
                requestId,
                requestType: "fetch",
                method,
                url,
                status: response.status,
                statusText: response.statusText,
                ok: response.ok,
                responseUrl: response.url,
                contentType: response.headers?.get?.("content-type"),
                startedAtMs,
                finishedAtMs,
                durationMs: finishedAtMs - startedAtMs,
                responsePreview,
              });
            });
  
            return response;
          },
          (err) => {
            safeSendJson({
              event: "request_failed",
              requestId,
              requestType: "fetch",
              method,
              url,
              startedAtMs,
              finishedAtMs: nowMs(),
              errorName: err?.name,
              errorMessage: err?.message || String(err),
            });
            throw err;
          }
        );
      };
  
      XMLHttpRequest.prototype.open = function interceptedXhrOpen(method, url) {
        this.__attendeeNetworkLog = {
          requestId: nextRequestId++,
          requestType: "xhr",
          method: method ? String(method).toUpperCase() : "GET",
          url: url ? String(url) : "<unknown>",
          startedAtMs: null,
          requestHeaders: {},
        };
  
        return originalXhrOpen.apply(this, arguments);
      };
  
      XMLHttpRequest.prototype.setRequestHeader = function interceptedXhrSetRequestHeader(name, value) {
        try {
          if (this.__attendeeNetworkLog) {
            this.__attendeeNetworkLog.requestHeaders[String(name)] = String(value);
          }
        } catch (err) {}
  
        return originalXhrSetRequestHeader.apply(this, arguments);
      };
  
      XMLHttpRequest.prototype.send = function interceptedXhrSend() {
        if (!enabled || !this.__attendeeNetworkLog) {
          return originalXhrSend.apply(this, arguments);
        }
  
        const metadata = this.__attendeeNetworkLog;
        metadata.startedAtMs = nowMs();
  
        this.addEventListener("loadend", function onXhrLoadEnd() {
          const finishedAtMs = nowMs();
  
          let responsePreview = "";
          try {
            // responseText throws unless responseType is "" or "text".
            if (this.responseType === "" || this.responseType === "text") {
              responsePreview = truncateForLog(this.responseText, maxResponseChars);
            } else {
              responsePreview = `<non-text responseType: ${this.responseType}>`;
            }
          } catch (err) {
            responsePreview = `<response body unavailable: ${err?.name || "Error"}: ${err?.message || String(err)}>`;
          }
  
          let responseUrl = metadata.url;
          try {
            responseUrl = this.responseURL || metadata.url;
          } catch (err) {}
  
          let contentType = null;
          try {
            contentType = this.getResponseHeader("content-type");
          } catch (err) {}
  
          safeSendJson({
            event: "request_finished",
            requestId: metadata.requestId,
            requestType: "xhr",
            method: metadata.method,
            url: metadata.url,
            status: this.status,
            statusText: this.statusText,
            ok: this.status >= 200 && this.status < 300,
            responseUrl,
            contentType,
            startedAtMs: metadata.startedAtMs,
            finishedAtMs,
            durationMs: finishedAtMs - metadata.startedAtMs,
            responsePreview,
          });
        });
  
        try {
          return originalXhrSend.apply(this, arguments);
        } catch (err) {
          safeSendJson({
            event: "request_failed",
            requestId: metadata.requestId,
            requestType: "xhr",
            method: metadata.method,
            url: metadata.url,
            startedAtMs: metadata.startedAtMs,
            finishedAtMs: nowMs(),
            errorName: err?.name,
            errorMessage: err?.message || String(err),
          });
          throw err;
        }
      };
    };
  })();


    window.startInterceptingFetchAndXhrRequests({ maxResponseChars: 500 });
  }

// Keeps Teams from using its proprietary SATIN / MUCH audio codecs, so meeting audio arrives as Opus.
// With SATIN, the inbound mainAudio track decodes to silence and Teams plays the speech through its own
// decoder stream instead, so the bot captures no audio. Teams reads whether to use these codecs
// (audioWasmCodec.enable) from the calling config it fetches, so we turn them off in that response.
//
// This has to wrap window.fetch while the payload runs at document start, before Teams' code keeps a reference to it.
// It is installed after the network request logger, so that logger still records the config exactly as the server sent it.
// The join shield bypass wraps window.fetch later and passes through to this wrapper.
class CustomAudioCodecConfigOverride {
    constructor() {
        this.configRequestsSeen = 0;
        this.disabledCustomAudioCodecs = [];
        this.rewriteErrors = [];
        this.reportedAtCallConnected = false;
    }

    static isCallingConfigRequest(input) {
        try {
            const rawUrl = input instanceof Request ? input.url : String(input);
            return new URL(rawUrl, window.location.href).pathname.startsWith('/config/v1/Skype/');
        } catch (_) {
            return false;
        }
    }

    // Turns off every audioWasmCodec in the config. Teams picks a variant per call type
    // (useInsertableStreams, useInsertableStreamsMultiparty, ...), so search the whole config.
    static disableCustomAudioCodecs(value, path, disabled) {
        if (!value || typeof value !== 'object')
            return disabled;
        for (const [key, child] of Object.entries(value)) {
            const childPath = path ? `${path}.${key}` : key;
            if (key === 'audioWasmCodec' && child?.enable) {
                disabled.push({ path: childPath, codec: child.codec ?? null });
                child.enable = false;
            } else {
                CustomAudioCodecConfigOverride.disableCustomAudioCodecs(child, childPath, disabled);
            }
        }
        return disabled;
    }

    static report(event, details = {}) {
        try { window.ws?.sendJson({ type: 'TeamsCustomAudioCodecOverride', event, ...details }); } catch (_) {}
    }

    // Never fails the page's request: if anything goes wrong, Teams gets the original response.
    async rewriteResponse(response) {
        // Only a 200 has a body to rewrite.
        if (response.status !== 200)
            return response;
        this.configRequestsSeen++;
        try {
            const config = await response.clone().json();
            // EXPERIMENT: ask for a spatial audio codec instead of turning custom codecs off.
            if (!SpatialAudioProbe.forceCodecInConfig(config))
                return response;

            const rewritten = new Response(JSON.stringify(config), {
                status: response.status,
                statusText: response.statusText,
                headers: response.headers,
            });
            Object.defineProperty(rewritten, 'url', { value: response.url });
            return rewritten;
        } catch (error) {
            this.rewriteErrors.push(error?.message ?? String(error));
            return response;
        }
    }

    install() {
        if (window.__attendeeCustomAudioCodecConfigOverrideInstalled)
            return;
        window.__attendeeCustomAudioCodecConfigOverrideInstalled = true;

        const override = this;
        const previousFetch = window.fetch;
        window.fetch = function customAudioCodecConfigOverrideFetch(input) {
            const fetchPromise = previousFetch.apply(this, arguments);
            if (!CustomAudioCodecConfigOverride.isCallingConfigRequest(input))
                return fetchPromise;
            return fetchPromise.then(response => override.rewriteResponse(response));
        };
    }

    // The config loads before the websocket to the bot is open, so report what happened once the call connects.
    reportAtCallConnected() {
        if (this.reportedAtCallConnected)
            return;
        this.reportedAtCallConnected = true;

        // EXPERIMENT: report the probe instead.
        window.spatialAudioProbe.start(this);
        return;

        let event;
        if (this.configRequestsSeen === 0) {
            // If Teams moves or renames the config request, SATIN can come back.
            event = 'ConfigNotIntercepted';
        } else if (this.disabledCustomAudioCodecs.length > 0) {
            // Teams' config had turned a custom codec on for this join, so the override was needed.
            event = 'DisabledInConfig';
        } else if (this.rewriteErrors.length > 0) {
            event = 'ConfigRewriteError';
        } else {
            event = 'NoCustomCodecInConfig';
        }
        CustomAudioCodecConfigOverride.report(event, {
            configRequestsSeen: this.configRequestsSeen,
            disabledCustomAudioCodecs: this.disabledCustomAudioCodecs,
            rewriteErrors: this.rewriteErrors.slice(0, 5),
        });

        // Teams initializes the codec asynchronously, so check a little later that it really stayed off.
        setTimeout(() => {
            try {
                const audioCodecManager = window.callManager?.activeCall?.mediaSession?.mediaSession?.getCurrentSession?.()?.audioCodecManager;
                if (!audioCodecManager) {
                    CustomAudioCodecConfigOverride.report('CodecManagerNotFound');
                } else if (audioCodecManager.isEnabled) {
                    CustomAudioCodecConfigOverride.report('NotBlocked', { configuredCodec: audioCodecManager.codecConfig?.codec ?? null });
                } else {
                    CustomAudioCodecConfigOverride.report('CodecOffAfterConnect');
                }
            } catch (error) {
                CustomAudioCodecConfigOverride.report('ReportError', { error: error?.message ?? String(error) });
            }
        }, 10000);
    }
}

// EXPERIMENT, do not merge: finds out whether the Teams server will send us spatial (multi-stream) audio.
// Expect the bot's recording and transcript to be broken while this is applied.
class SpatialAudioProbe {
    // Set to 'MUCHv3' to try the newer version, or 'SatinFB' as a control.
    static codec = 'MUCHv2';
    static payloadTypes = { MUCHv2: 113, MUCHv3: 96, SatinFB: 109 };
    static sdpNames = { MUCHv2: 'x-much2', MUCHv3: 'x-much3', SatinFB: 'SATINFB' };
    static reportIntervalMs = 10000;
    static maxReports = 30;

    constructor() {
        this.configsForced = 0;
        this.originalCodecConfigs = [];
        this.audioCodecsInSdp = [];
        this.subscribedProviders = new WeakSet();
        this.sourceIds = new Set();
        this.maxSimultaneousSources = 0;
        this.codecPacketsReceived = 0;
    }

    static forceCodecInConfig(config) {
        const mediaAgent = config?.SkypeWebMedia?.mediaAgent;
        // Relay config responses don't have this.
        if (!mediaAgent)
            return false;
        const base = mediaAgent.useInsertableStreamsMultiparty || mediaAgent.useInsertableStreams || {};
        window.spatialAudioProbe.originalCodecConfigs.push(base.audioWasmCodec ?? null);
        for (const key of ['useInsertableStreams', 'useInsertableStreamsMultiparty']) {
            mediaAgent[key] = {
                ...base,
                audioWasmCodec: {
                    ...base.audioWasmCodec,
                    enable: true,
                    codec: SpatialAudioProbe.codec,
                    enableSend: false, // Keep sending Opus
                    requireWorker: false, // Don't fail the call if the decoder can't load
                    fallbackThreshold: -1, // Don't switch codecs mid-call because decoding is slow
                },
            };
        }
        window.spatialAudioProbe.configsForced++;
        return true;
    }

    // Records the audio codecs in each offer and answer. Teams drops a refused codec from later offers, so we can't just look at the end.
    recordSdp(side, description) {
        try {
            const audioSection = description?.sdp?.split(/^m=/m).find(section => section.startsWith('audio'));
            if (!audioSection)
                return;
            const codecs = [...audioSection.matchAll(/^a=rtpmap:(\d+ \S+)/gm)].map(match => match[1]);
            const entry = { side, type: description.type, codecs };
            const previous = this.audioCodecsInSdp.findLast(e => e.side === side);
            if (this.audioCodecsInSdp.length < 20 && JSON.stringify(previous) !== JSON.stringify(entry))
                this.audioCodecsInSdp.push(entry);
        } catch (_) {}
    }

    start(configOverride) {
        this.configOverride = configOverride;
        let reports = 0;
        const tick = async () => {
            try {
                await this.report();
            } catch (error) {
                this.send({ verdict: 'INCONCLUSIVE: probe error', error: error?.message ?? String(error) });
            }
            if (++reports < SpatialAudioProbe.maxReports)
                setTimeout(tick, SpatialAudioProbe.reportIntervalMs);
        };
        // Teams sets up the codec asynchronously. Subscribe early so that we don't miss speech, and report later.
        setTimeout(tick, 2000);
    }

    send(details) {
        window.ws?.sendJson({ type: 'SpatialAudioProbe', requestedCodec: SpatialAudioProbe.codec, ...details });
    }

    subscribe(provider) {
        if (!provider || this.subscribedProviders.has(provider))
            return;
        this.subscribedProviders.add(provider);
        provider.on('onStreamSourcesUpdated', (ids) => {
            const activeIds = [...new Set(ids.filter(id => id !== 0))];
            activeIds.forEach(id => this.sourceIds.add(id));
            this.maxSimultaneousSources = Math.max(this.maxSimultaneousSources, activeIds.length);
        });
    }

    async getReceivedAudio(session) {
        const stats = await session.peerConnection?.getStats();
        if (!stats)
            return [];
        return [...stats.values()].filter(s => s.type === 'inbound-rtp' && s.kind === 'audio').map(s => ({
            codec: stats.get(s.codecId)?.mimeType ?? null,
            payloadType: stats.get(s.codecId)?.payloadType ?? null,
            packetsReceived: s.packetsReceived,
        }));
    }

    getVerdict(manager, provider) {
        const context = manager?.codecContext;
        if (this.configsForced === 0)
            return 'INCONCLUSIVE: Teams calling config was not rewritten';
        if (!manager)
            return 'INCONCLUSIVE: audioCodecManager not found';
        if (!manager.isEnabled || !manager.wasmModulesAvailable || context?.initFailed || manager.fallbackRequired)
            return 'INCONCLUSIVE: the client could not start the decoder';
        if (context.codec !== SpatialAudioProbe.codec)
            return 'INCONCLUSIVE: the client did not select the codec';

        if (provider?.active && this.maxSimultaneousSources >= 2)
            return 'SUPPORTED: receiving multiple separate sources at once';
        if (provider?.active && this.codecPacketsReceived > 0)
            return 'SUPPORTED: receiving the codec, need people talking at once to see separate sources';
        if (provider?.active)
            return 'NEGOTIATED: the server accepted the codec, no packets seen yet';

        const payloadType = SpatialAudioProbe.payloadTypes[SpatialAudioProbe.codec];
        const offered = this.audioCodecsInSdp.some(e => e.side === 'local' && e.codecs.some(c => c.startsWith(`${payloadType} L16/48000/2`)));
        if (!offered)
            return 'INCONCLUSIVE: the codec was not in our SDP';
        if (context.disabledRemotely)
            return 'NOT SUPPORTED: the server left the codec out of its SDP';
        return 'INCONCLUSIVE: negotiation not finished';
    }

    async report() {
        const session = window.callManager?.activeCall?.mediaSession?.mediaSession?.getCurrentSession?.();
        const manager = session?.audioCodecManager;
        const provider = manager?.decoder?.getUnmixedAudioProvider?.();
        this.subscribe(provider);

        const receivedAudio = session ? await this.getReceivedAudio(session) : [];
        const payloadType = SpatialAudioProbe.payloadTypes[SpatialAudioProbe.codec];
        for (const received of receivedAudio) {
            if (received.payloadType === payloadType && received.codec === 'audio/L16')
                this.codecPacketsReceived = Math.max(this.codecPacketsReceived, received.packetsReceived);
        }

        const participants = window.callManager?.activeCall?.participants || [];
        this.send({
            verdict: this.getVerdict(manager, provider),
            maxSimultaneousSources: this.maxSimultaneousSources,
            sourceIds: [...this.sourceIds].map(id => ({ id, matchesParticipant: participants.some(p => p.hasAudioSource?.(id)) })),
            receivedAudio,
            remoteMentionsCodec: this.audioCodecsInSdp.some(e => e.side === 'remote' && e.codecs.some(c => c.toLowerCase().includes(` ${SpatialAudioProbe.sdpNames[SpatialAudioProbe.codec].toLowerCase()}/`))),
            audioCodecsInSdp: this.audioCodecsInSdp,
            codecContext: manager?.codecContext ?? null,
            negotiated: provider?.active ?? null,
            streamCount: provider?.streams?.length ?? null,
            healerCapabilities: manager?.decoder?.healerCapabilities ?? null,
            sessionEvents: manager?.getSessionEvents?.() ?? null,
            configsForced: this.configsForced,
            originalCodecConfigs: this.originalCodecConfigs,
            rewriteErrors: this.configOverride.rewriteErrors.slice(0, 5),
        });
    }
}

window.spatialAudioProbe = new SpatialAudioProbe();

window.customAudioCodecConfigOverride = new CustomAudioCodecConfigOverride();
window.customAudioCodecConfigOverride.install();
