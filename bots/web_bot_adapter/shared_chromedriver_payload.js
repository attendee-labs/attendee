// Holds the state of a bot video output stream. We need this class because there are two bot video output streams, one for webcam and one for screenshare.
class BotVideoOutputStream {
    constructor({
        turnOnInput = () => {},
        turnOffInput = () => {},
        ensureMicOn = () => {},
        ensureMicOff = () => {},
        getGainNode = () => {},
        getAudioContext = () => {},
        createSourceAudioTrack = () => {},
        startMicFollowingAudio = () => {},
        stopMicFollowingAudio = () => {},
    }) {
        this.turnOnInput = turnOnInput;
        this.turnOffInput = turnOffInput;
        this.ensureMicOn = ensureMicOn;
        this.ensureMicOff = ensureMicOff;
        this.getGainNode = getGainNode;
        this.getAudioContext = getAudioContext;
        this.createSourceAudioTrack = createSourceAudioTrack;
        this.startMicFollowingAudio = startMicFollowingAudio;
        this.stopMicFollowingAudio = stopMicFollowingAudio;

        // --- VIDEO SOURCE SETUP (single source canvas) ---
        this.canvas = document.createElement("canvas");
        // Canvas must be 1280x640. Needed to work in Teams.
        this.canvasWidthForImage = 1280;
        this.canvasHeightForImage = 640;
        this.canvas.width = this.canvasWidthForImage;
        this.canvas.height = this.canvasHeightForImage;
        this.canvasCtx = this.canvas.getContext("2d");
        this.imageRedrawInterval = null;
        this.imageRedrawBurstInterval = null;
        this.imageRedrawBurstTimeout = null;
        this.imageToDraw = null;
        this.imageDrawParams = null;

        this.canvasCtx.fillStyle = "black";
        this.canvasCtx.fillRect(0, 0, this.canvas.width, this.canvas.height);

        const sourceVideoStream = this.canvas.captureStream(30); // NEEDS to be 30 or Google Meet complains

        // This is our *source* video track; we will CLONE it for callers.
        const videoTracks = sourceVideoStream.getVideoTracks();
        this.sourceVideoTrack = videoTracks[0] || null;

        this.videoElement = null;
        this.videoRafId = null;
        this.videoAudioSource = null;
    }

    /**
     * Display a PNG image on the virtual webcam.
     *
     * @param {ArrayBuffer|Uint8Array} imageBytes - Raw PNG bytes.
     * @returns {Promise<void>}
     */
    // 3 non-obvious things you need to do to make this work:
    // 1. Image needs to be redrawn on canvas
    // 2. Canvas needs to have a fixed "reasonable" size
    async displayImage(imageBytes) {
        this._stopVideoPlayback(); // Ensure no video is currently drawing

        if (!imageBytes) {
            throw new Error("displayImage: imageBytes is required.");
        }

        let buffer;
        if (imageBytes instanceof ArrayBuffer) {
            buffer = imageBytes;
        } else if (ArrayBuffer.isView(imageBytes)) {
            buffer = imageBytes.buffer;
        } else {
            throw new Error(
                "displayImage: expected ArrayBuffer or TypedArray for imageBytes."
            );
        }

        const blob = new Blob([buffer], { type: this._detectImageType(buffer) });
        const url = URL.createObjectURL(blob);
        try {
            this.imageToDraw = await this._loadImage(url);
            this.canvas.width = this.canvasWidthForImage;
            this.canvas.height = this.canvasHeightForImage;
            this.imageDrawParams = this.calculateImageDrawParamsForLetterBoxing(this.imageToDraw.width, this.imageToDraw.height);
            this._drawImage();
            // Set up an interval that redraws the image every 1000ms. Needed to work in Teams.
            if (!this.imageRedrawInterval) {
                this.imageRedrawInterval = setInterval(() => this._drawImage(), 1000);
            }
            this.ensureInputOn();

            // Capture last image bytes, so that we can display it again if we play a video
            this.lastImageBytes = imageBytes;
        } finally {
            URL.revokeObjectURL(url);
        }
    }

    _loadImage(url) {
        return new Promise((resolve, reject) => {
            const img = new Image();
            img.onload = () => resolve(img);
            img.onerror = (err) => reject(err);
            img.src = url;
        });
    }

    _detectImageType(buffer) {
        const bytes = new Uint8Array(buffer);
        if (bytes[0] === 0xFF && bytes[1] === 0xD8 && bytes[2] === 0xFF) {
            return "image/jpeg";
        }
        return "image/png";
    }

    ensureInputOn() {
        try {
            this.turnOnInput && this.turnOnInput();
        } catch (e) {
            console.error("Error in turnOnInput callback:", e);
        }
    }

    ensureInputOff() {
        try {
            this.turnOffInput && this.turnOffInput();
        } catch (e) {
            console.error("Error in turnOffInput callback:", e);
        }
    }

    isVideoPlaying() {
        return !!this.videoElement && !this.videoElement.paused && !this.videoElement.ended;
    }

    /**
     * Play a video (with audio) through the virtual webcam/mic.
     *
     * @param {string} videoUrl - URL of the video to play.
     * @param {boolean} loop - Whether to loop the video.
     * @returns {Promise<void>}
     */
    async playVideo(videoUrl, loop, muteVideo) {
        if (!videoUrl) {
            throw new Error("playVideo: videoUrl is required.");
        }

        this._stopVideoPlayback();
        this._stopImageRedrawInterval();

        if (!this.videoElement) {
            this.videoElement = document.createElement("video");
            this.videoElement.playsInline = true;
        }

        this.videoElement.muted = muteVideo;
        this.videoElement.src = videoUrl;
        this.videoElement.loop = loop;
        this.videoElement.autoplay = true;
        this.videoElement.crossOrigin = "anonymous";

        if (!this.videoAudioSource) {
            // Create a Web Audio source for the video element
            this.videoAudioSource =
                this.getAudioContext().createMediaElementSource(this.videoElement);
            this.videoAudioSource.connect(this.getGainNode());
            // (Optional) also connect to speakers:
            // this.videoAudioSource.connect(this.audioContext.destination);
        }

        if (this.getAudioContext().state === "suspended") {
            await this.getAudioContext().resume();
        }

        await this.videoElement.play();
        this.ensureInputOn();
        if (!muteVideo)
            this.ensureMicOn();

        this._startVideoDrawingLoop();

        // Add event listener for when video ends to display the last image
        this.videoEndedHandler = () => {
            // If we had an image, display it again keep the input on if not turn it off
            if (this.lastImageBytes) {
                this.displayImage(this.lastImageBytes);
            }
            else {
                this.ensureInputOff();
            }
        };
        this.videoElement.addEventListener('ended', this.videoEndedHandler);
    }



    /**
     * Play a video by fetching it first and using a blob URL.
     *
     * Useful for environments with restrictive CSP (e.g., Teams).
     *
     * @param {string} videoUrl - URL of the video to play.
     * @param {boolean} loop - Whether to loop the video.
     * @returns {Promise<void>}
     */
    async playVideoWithBlobUrl(videoUrl, loop, muteVideo) {
        if (!videoUrl) {
            throw new Error("playVideoWithBlobUrl: videoUrl is required.");
        }

        this._stopVideoPlayback();
        this._stopImageRedrawInterval();

        if (!this.videoElement) {
            this.videoElement = document.createElement("video");
            this.videoElement.playsInline = true;
        }

        // Fetch video and create a blob URL to avoid CSP violations.
        let videoBlobUrl = null;
        try {
            const response = await fetch(videoUrl);
            if (!response.ok) {
                throw new Error(`Failed to fetch video: ${response.status} ${response.statusText}`);
            }

            const contentLength = response.headers.get("content-length");
            if (contentLength) {
                const sizeMB = parseInt(contentLength, 10) / 1024 / 1024;
                if (sizeMB > 100) {
                    console.warn(
                        `Large video detected (${Math.round(sizeMB * 100) / 100} MB). ` +
                        "This will be loaded entirely into memory."
                    );
                    window.ws.sendJson({
                        type: 'LargeVideoDetectedWarning',
                        message: `In playVideoWithBlobUrl large video detected (${Math.round(sizeMB * 100) / 100} MB). This will be loaded entirely into memory.`
                    });
                }
            }

            const blob = await response.blob();
            videoBlobUrl = URL.createObjectURL(blob);
        } catch (fetchError) {
            throw new Error(`Failed to fetch video for playback: ${fetchError.message}`);
        }

        this.videoBlobUrl = videoBlobUrl;

        this.videoElement.muted = muteVideo;
        this.videoElement.src = videoBlobUrl;
        this.videoElement.loop = loop;
        this.videoElement.autoplay = true;
        this.videoElement.crossOrigin = "anonymous";

        if (!this.videoAudioSource) {
            // Create a Web Audio source for the video element
            this.videoAudioSource =
                this.getAudioContext().createMediaElementSource(this.videoElement);
            this.videoAudioSource.connect(this.getGainNode());
            // (Optional) also connect to speakers:
            // this.videoAudioSource.connect(this.audioContext.destination);
        }

        if (this.getAudioContext().state === "suspended") {
            await this.getAudioContext().resume();
        }

        await this.videoElement.play();
        this.ensureInputOn();
        if (!muteVideo)
            this.ensureMicOn();

        this._startVideoDrawingLoop();

        // Add event listener for when video ends to display the last image
        this.videoEndedHandler = () => {
            // If we had an image, display it again keep the input on if not turn it off
            if (this.lastImageBytes) {
                this.displayImage(this.lastImageBytes);
            }
            else {
                this.ensureInputOff();
            }
            if (this.videoBlobUrl) {
                URL.revokeObjectURL(this.videoBlobUrl);
                this.videoBlobUrl = null;
            }
        };
        this.videoElement.addEventListener("ended", this.videoEndedHandler);
    }



    _startVideoDrawingLoop() {
        if (!this.videoElement) return;

        let lastDrawTime = 0;
        const drawInterval = 1000 / 15; // ~15fps (60fps / 4)

        const drawFrame = (timestamp) => {
            if (
                !this.videoElement ||
                this.videoElement.paused ||
                this.videoElement.ended
            ) {
                this.videoRafId = null;
                return;
            }

            // Only draw if enough time has passed (throttle to 1/3 of normal rate)
            if (timestamp - lastDrawTime >= drawInterval) {
                // Resize canvas on first valid frame
                const vw = this.videoElement.videoWidth;
                const vh = this.videoElement.videoHeight;
                if (vw && vh && (this.canvas.width !== vw || this.canvas.height !== vh)) {
                    this.canvas.width = vw;
                    this.canvas.height = vh;
                }

                this.canvasCtx.drawImage(
                    this.videoElement,
                    0,
                    0,
                    this.canvas.width,
                    this.canvas.height
                );

                lastDrawTime = timestamp;
            }

            this.videoRafId = requestAnimationFrame(drawFrame);
        };

        this.videoRafId = requestAnimationFrame(drawFrame);
    }

    _stopVideoPlayback() {
        if (this.videoRafId != null) {
            cancelAnimationFrame(this.videoRafId);
            this.videoRafId = null;
        }
        if (this.videoBlobUrl) {
            URL.revokeObjectURL(this.videoBlobUrl);
            this.videoBlobUrl = null;
        }
        if (this.videoElement) {
            this.videoElement.pause();
            // Remove the ended event listener if it exists
            if (this.videoEndedHandler) {
                this.videoElement.removeEventListener('ended', this.videoEndedHandler);
                this.videoEndedHandler = null;
            }
            // Keep src in case you want to resume later; or clear it:
            // this.videoElement.src = "";
        }
    }

    _drawImage() {
        this.canvasCtx.drawImage(this.imageToDraw, this.imageDrawParams.offsetX, this.imageDrawParams.offsetY, this.imageDrawParams.width, this.imageDrawParams.height);
    }

    // Redraws the static image at 30 fps for a few seconds. Call this when the encoder sends a new keyframe.
    // The keyframe of a static image starts out heavily compressed, and the encoder sharpens it a little with each
    // following frame. At the normal 1 fps redraw that takes about a minute; at 30 fps it takes a few seconds.
    burstImageRedraw(durationMs = 5000) {
        if (!this.imageRedrawInterval)
            return; // Not showing a static image
        clearTimeout(this.imageRedrawBurstTimeout);
        if (!this.imageRedrawBurstInterval)
            this.imageRedrawBurstInterval = setInterval(() => this._drawImage(), 33);
        this.imageRedrawBurstTimeout = setTimeout(() => this._stopImageRedrawBurst(), durationMs);
    }

    _stopImageRedrawBurst() {
        clearTimeout(this.imageRedrawBurstTimeout);
        this.imageRedrawBurstTimeout = null;
        if (this.imageRedrawBurstInterval) {
            clearInterval(this.imageRedrawBurstInterval);
            this.imageRedrawBurstInterval = null;
        }
    }

    _stopImageRedrawInterval() {
        this._stopImageRedrawBurst();
        if (this.imageRedrawInterval) {
            clearInterval(this.imageRedrawInterval);
            this.imageRedrawInterval = null;
        }
    }



    calculateImageDrawParamsForLetterBoxing(imageWidth, imageHeight) {
        const imgAspect = imageWidth / imageHeight;
        const canvasAspect = this.canvas.width / this.canvas.height;
        
        // Calculate dimensions to fit image within canvas with letterboxing
        let renderWidth, renderHeight, offsetX, offsetY;
        
        if (imgAspect > canvasAspect) {
            // Image is wider than canvas (horizontal letterboxing)
            renderWidth = this.canvas.width;
            renderHeight = this.canvas.width / imgAspect;
            offsetX = 0;
            offsetY = (this.canvas.height - renderHeight) / 2;
        } else {
            // Image is taller than canvas (vertical letterboxing)
            renderHeight = this.canvas.height;
            renderWidth = this.canvas.height * imgAspect;
            offsetX = (this.canvas.width - renderWidth) / 2;
            offsetY = 0;
        }
        
        return {
            offsetX: offsetX,
            offsetY: offsetY,
            width: renderWidth,
            height: renderHeight
        };
    }



    /**
     * Play a MediaStream (e.g. from a WebRTC peer connection) through the
     * virtual webcam and mic.
     *
     * - Video tracks are drawn onto the canvas (same path as playVideo).
     * - Audio tracks, if present, are routed into the same gainNode /
     *   virtual mic pipeline as playPCMAudio / playVideo.
     *
     * @param {MediaStream} mediaStream
     * @returns {Promise<void>}
     */
    async playMediaStream(mediaStream) {
        if (!(mediaStream instanceof MediaStream)) {
            throw new Error("playMediaStream: mediaStream must be a MediaStream.");
        }
        try{

            // Stop any previous video playback and image redraw loop
            this._stopVideoPlayback();
            this._stopImageRedrawInterval();

            if (!this.videoElement) {
                this.videoElement = document.createElement("video");
                this.videoElement.playsInline = true;
            }

            this.videoElement.muted = true;
            // Attach the MediaStream to the video element
            this.videoElement.srcObject = mediaStream;
            this.videoElement.loop = false;
            this.videoElement.autoplay = true;

            ///---- NOT SURE IF WE NEED THIS
            this.createSourceAudioTrack();

            // (Re)wire a MediaStreamAudioSourceNode from the stream into the same gainNode
            if (this.mediaStreamAudioSource) {
                this.mediaStreamAudioSource.disconnect();
            }
            this.mediaStreamAudioSource =
                this.getAudioContext().createMediaStreamSource(mediaStream);
            this.mediaStreamAudioSource.connect(this.getGainNode());
            ///----

            if (this.getAudioContext().state === "suspended") {
                await this.getAudioContext().resume();
            }

            await this.videoElement.play();
            this.ensureInputOn();
            if (window.initialData?.muteBotBetweenVoiceAgentTurns) {
                // Rather than keeping the mic on for the whole stream, turn it on only while the stream is audible
                this.startMicFollowingAudio(this.mediaStreamAudioSource);
            } else {
                this.ensureMicOn();
            }

            this._startVideoDrawingLoop();
        }
        catch (e) {
            window.ws.sendJson({
                type: 'PLAY_MEDIA_STREAM_ERROR',
                error: e.message
            });
        }
    }

    async stopMediaStream() {
        this._stopVideoPlayback();
        this.stopMicFollowingAudio();

        // If we had an image, display it again keep the input on if not turn it off
        if (this.lastImageBytes) {
            this.displayImage(this.lastImageBytes);
        }
        else {
            this.ensureInputOff();
        }
    }
}

class BotOutputManager {
    // Following a media stream's audio: how often to check it, how many recent samples to check
    // (about 43 ms at 48 kHz), how loud it must be to count as audible (-50 dBFS), and how long it
    // must stay quiet before the mic turns off (the same delay playPCMAudio uses)
    static AUDIO_FOLLOWER_POLL_MS = 50;
    static AUDIO_FOLLOWER_WINDOW_SIZE = 2048;
    static AUDIO_FOLLOWER_AUDIBLE_RMS = 0.00316;
    static AUDIO_FOLLOWER_SILENCE_MS = 2000;
    // How long a stopped stream keeps the mic on, waiting for it to restart at another destination.
    // On Zoom web a switch out of screenshare took up to about 1.9 s, so 2 s was too tight.
    static AUDIO_FOLLOWER_SWITCH_HOLD_MS = 4000;

    /**
     * @param {Object} callbacks
     * @param {Function} [callbacks.turnOnWebcam]
     * @param {Function} [callbacks.turnOffWebcam]
     * @param {Function} [callbacks.turnOnMic]
     * @param {Function} [callbacks.turnOffMic]
     * @param {Function} [callbacks.getPeerConnections] Returns the platform's peer connections, so the webcam's senders can be found
     * @param {boolean} [callOriginalGetUserMedia=false]
     * @param {boolean} [burstStaticImageRedrawOnKeyframe=false] See StaticImageWebcamEncoderTuner. Needs getPeerConnections.
     * @param {boolean} [maintainResolutionForStaticImage=false] See StaticImageWebcamEncoderTuner. Needs getPeerConnections.
     * @param {boolean} [doubleStaticImageLayerResolution=false] See StaticImageWebcamEncoderTuner.
     */
    constructor({
        turnOnWebcam = () => {},
        turnOffWebcam = () => {},
        turnOnScreenshare = () => {},
        turnOffScreenshare = () => {},
        turnOnMic = () => {},
        turnOffMic = () => {},
        getPeerConnections = null,
        callOriginalGetUserMedia = false,
        burstStaticImageRedrawOnKeyframe = false,
        maintainResolutionForStaticImage = false,
        doubleStaticImageLayerResolution = false,
    } = {}) {
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
            throw new Error("navigator.mediaDevices.getUserMedia is not available in this context.");
        }

        this.turnOnWebcam = turnOnWebcam;
        this.turnOffWebcam = turnOffWebcam;
        this.turnOnScreenshare = turnOnScreenshare;
        this.turnOffScreenshare = turnOffScreenshare;
        this.turnOnMic = turnOnMic;
        this.turnOffMic = turnOffMic;
        this.callOriginalGetUserMedia = callOriginalGetUserMedia;
        
        // We don't create the sourceAudioTrack until we need it. Otherwise it will play through the speakers. Not sure why this happens.
        this.sourceAudioTrack = null;

        // ---- AUDIO QUEUE STATE ----
        this.audioQueue = [];
        this.isPlayingAudioQueue = false;
        this.nextPlayTime = 0;
        this.sampleRate = 44100;
        this.numChannels = 1;
        this.turnOffMicTimeout = null;

        // ---- MIC FOLLOWING A MEDIA STREAM (e.g. a voice agent) ----
        this.audioFollower = null;
        this.audioFollowerMicOffTimeout = null;
        this.audioFollowerMicToggleCount = 0;

        this._originalGetUserMedia = navigator.mediaDevices.getUserMedia.bind(
            navigator.mediaDevices
        );

        // --- BOT OUTPUT PEER CONNECTION SETUP ---
        this.botOutputPeerConnection = null;
        this.botOutputMediaStream = null;
        this.botOutputMediaStreamOutputDestination = null;
        this.botOutputMediaStreamIsReadyInterval = null;

        // Webcam video output stream
        this.webcamVideoOutputStream = new BotVideoOutputStream({
            turnOnInput: this.turnOnWebcam,
            turnOffInput: this.turnOffWebcam,
            ensureMicOn: () => this.ensureMicOn(),
            ensureMicOff: () => this.ensureMicOff(),
            getGainNode: () => this.gainNode,
            getAudioContext: () => this.audioContext,
            createSourceAudioTrack: () => this._createSourceAudioTrack(),
            startMicFollowingAudio: (sourceNode) => this.startMicFollowingAudio(sourceNode),
            stopMicFollowingAudio: () => this.stopMicFollowingAudio(),
        });

        if ((getPeerConnections && (burstStaticImageRedrawOnKeyframe || maintainResolutionForStaticImage)) || doubleStaticImageLayerResolution) {
            this.staticImageWebcamEncoderTuner = new StaticImageWebcamEncoderTuner({
                webcamVideoOutputStream: this.webcamVideoOutputStream,
                getPeerConnections: getPeerConnections,
                burstRedrawOnKeyframe: burstStaticImageRedrawOnKeyframe,
                maintainResolution: maintainResolutionForStaticImage,
                doubleLayerResolution: doubleStaticImageLayerResolution,
            });
        }

        this.screenShareVideoOutputStream = new BotVideoOutputStream({
            turnOnInput: this.turnOnScreenshare,
            turnOffInput: this.turnOffScreenshare,
            ensureMicOn: () => this.ensureMicOn(),
            ensureMicOff: () => this.ensureMicOff(),
            getGainNode: () => this.gainNode,
            getAudioContext: () => this.audioContext,
            createSourceAudioTrack: () => this._createSourceAudioTrack(),
            startMicFollowingAudio: (sourceNode) => this.startMicFollowingAudio(sourceNode),
            stopMicFollowingAudio: () => this.stopMicFollowingAudio(),
        });

        this._installGetUserMediaInterceptor();
        this._installGetDisplayMediaInterceptor();
    }

    _createSourceAudioTrack() {
        if (this.sourceAudioTrack) {
            return;
        }

        // --- AUDIO SOURCE SETUP (single source) ---
        this.audioContext = new AudioContext();
        this.gainNode = this.audioContext.createGain();
        this.audioDestination = this.audioContext.createMediaStreamDestination();

        this.gainNode.gain.value = 1.0;

        this.gainNode.connect(this.audioDestination);
        this.gainNode.connect(this.audioContext.destination); // This causes it to play through the speakers

        // This is our *source* audio track; we will CLONE it for callers.
        const audioTracks = this.audioDestination.stream.getAudioTracks();
        this.sourceAudioTrack = audioTracks[0] || null;
    }

    _installGetUserMediaInterceptor() {
        const self = this;

        navigator.mediaDevices.getUserMedia = async function interceptedGetUserMedia(
            constraints
        ) {
            const needAudio =
                !!(constraints && constraints.audio !== false && constraints.audio != null);
            const needVideo =
                !!(constraints && constraints.video !== false && constraints.video != null);

            // Edge-case: if nothing is requested, just delegate.
            if (!needAudio && !needVideo) {
                return self._originalGetUserMedia(constraints);
            }

            let originalStream;
            if (self.callOriginalGetUserMedia) {
              try {
                  // We discard the real tracks anyway and substitute our own virtual
                  // stream, so call the *original* getUserMedia with relaxed constraints
                  // just to trigger permissions. This avoids OverconstrainedError when
                  // the app (e.g. Zoom) requests a specific { deviceId: { exact: ... } }
                  // device that doesn't exist in the bot's container.
                  originalStream = await self._originalGetUserMedia({
                      audio: needAudio,
                      video: needVideo,
                  });
                } catch (err) {
                    console.error("Error from original getUserMedia:", err);
                    window.ws?.sendJson({
                        type: 'GET_USER_MEDIA_ERROR',
                        name: err?.name,
                        message: err?.message,
                        constraint: err?.constraint,
                        requestedConstraints: { audio: needAudio, video: needVideo },
                    });
                    throw err; // propagate the same error to the caller
                }

                // If for some reason we didn't get a stream, just bail out.
                if (!originalStream || typeof originalStream.getTracks !== "function") {
                    return originalStream;
                }

                // Stop any real tracks so we’re not actually using the real devices.
                originalStream.getTracks().forEach(t => t.stop());
            }

            // Build the virtual stream we want to expose to the app.
            const stream = new MediaStream();

            if (needVideo && self.webcamVideoOutputStream.sourceVideoTrack) {
                // Clone from the source so app-level stop() doesn't kill our source. Otherwise this won't work in Teams.
                const videoClone = self.webcamVideoOutputStream.sourceVideoTrack.clone();
                stream.addTrack(videoClone);
            }

            if (needAudio) {
                // You need to initialize the source audio track here. It will play through the speakers if you initialize it in the constructor.
                self._createSourceAudioTrack();
                const audioClone = self.sourceAudioTrack.clone();
                stream.addTrack(audioClone);
            }

            return stream;
        };
    }

    _installGetDisplayMediaInterceptor() {
        const self = this;

        navigator.mediaDevices.getDisplayMedia = async function interceptedGetDisplayMedia(
            constraints
        ) {
            const needVideo =
                !!(constraints && constraints.video !== false && constraints.video != null);

            // Edge-case: if nothing is requested, just delegate.
            if (!needVideo) {
                return self._originalGetDisplayMedia(constraints);
            }

            const stream = new MediaStream();

            if (needVideo && self.screenShareVideoOutputStream.sourceVideoTrack) {
                // Clone from the source so app-level stop() doesn't kill our source. Otherwise this won't work in Teams.
                const videoClone = self.screenShareVideoOutputStream.sourceVideoTrack.clone();
                stream.addTrack(videoClone);
            }

            return stream;
        };
    }

    ensureMicOn() {
        try {
            this.turnOnMic && this.turnOnMic();
        } catch (e) {
            console.error("Error in turnOnMic callback:", e);
        }
    }

    disableMic() {
        try {
            this.turnOffMic && this.turnOffMic();
        } catch (e) {
            console.error("Error in turnOffMic callback:", e);
        }
    }

    /**
     * Keep the mic on only while the given audio is audible, the way playPCMAudio does for output audio:
     * turn it on as soon as the audio gets loud enough, and off once it has been quiet for SILENCE_MS.
     *
     * An AnalyserNode only keeps the latest samples; reading them every POLL_MS is far cheaper
     * than an AudioWorklet or ScriptProcessorNode that would run on every audio block.
     *
     * @param {AudioNode} sourceNode - Node carrying the audio to follow
     */
    startMicFollowingAudio(sourceNode) {
        this.stopMicFollowingAudio();
        // A stream moving to another destination (webcam to screenshare) stops and restarts its follower
        // one to two seconds apart, so a mic that was on stays on through the switch
        const micOn = this.audioFollowerMicOffTimeout != null;
        clearTimeout(this.audioFollowerMicOffTimeout);
        this.audioFollowerMicOffTimeout = null;
        if (!sourceNode || !this.audioContext) {
            // Nothing to listen to, so fall back to keeping the mic on
            this.ensureMicOn();
            return;
        }

        const analyser = this.audioContext.createAnalyser();
        analyser.fftSize = BotOutputManager.AUDIO_FOLLOWER_WINDOW_SIZE;
        sourceNode.connect(analyser);

        this.audioFollower = {
            sourceNode,
            analyser,
            samples: new Float32Array(analyser.fftSize),
            micOn,
            lastAudibleAt: micOn ? performance.now() : 0,
            interval: setInterval(() => this._updateMicFromFollowedAudio(), BotOutputManager.AUDIO_FOLLOWER_POLL_MS),
        };
    }

    stopMicFollowingAudio() {
        const follower = this.audioFollower;
        if (!follower) {
            return;
        }
        this.audioFollower = null;

        clearInterval(follower.interval);
        try {
            follower.sourceNode.disconnect(follower.analyser);
        } catch (e) {
            // Already disconnected
        }

        // Turn the mic off after a hold long enough for a destination switch, unless a new follower takes it over first
        if (follower.micOn) {
            clearTimeout(this.audioFollowerMicOffTimeout);
            this.audioFollowerMicOffTimeout = setTimeout(() => {
                this.audioFollowerMicOffTimeout = null;
                if (!this.isPlayingAudioQueue) {
                    this.disableMic();
                }
            }, BotOutputManager.AUDIO_FOLLOWER_SWITCH_HOLD_MS);
        }
    }

    _updateMicFromFollowedAudio() {
        const follower = this.audioFollower;
        if (!follower) {
            return;
        }

        const samples = follower.samples;
        follower.analyser.getFloatTimeDomainData(samples);
        let sumOfSquares = 0;
        for (let i = 0; i < samples.length; i++) {
            sumOfSquares += samples[i] * samples[i];
        }
        const rms = Math.sqrt(sumOfSquares / samples.length);
        const now = performance.now();

        if (rms >= BotOutputManager.AUDIO_FOLLOWER_AUDIBLE_RMS) {
            follower.lastAudibleAt = now;
            if (!follower.micOn) {
                follower.micOn = true;
                this.ensureMicOn();
                this._logAudioFollowerMicToggle(true, rms);
            }
            return;
        }

        // Output audio may be playing through the same mic, so leave it on until that queue is done too
        if (follower.micOn && now - follower.lastAudibleAt >= BotOutputManager.AUDIO_FOLLOWER_SILENCE_MS && !this.isPlayingAudioQueue) {
            follower.micOn = false;
            this.disableMic();
            this._logAudioFollowerMicToggle(false, rms);
        }
    }

    // A chatty stream toggles the mic often, so only log the first few toggles and then every 50th
    _logAudioFollowerMicToggle(micOn, rms) {
        this.audioFollowerMicToggleCount++;
        const count = this.audioFollowerMicToggleCount;
        if (count > 10 && count % 50 !== 0) {
            return;
        }
        window.ws?.sendJson({
            type: 'AudioFollowerMicToggle',
            micOn: micOn,
            rms: Math.round(rms * 10000) / 10000,
            toggleCount: count,
        });
    }

    async displayImage(imageBytes) {
        return this.webcamVideoOutputStream.displayImage(imageBytes);
    }

    isVideoPlaying() {
        return this.webcamVideoOutputStream.isVideoPlaying();
    }

    async playVideo(videoUrl, loop, muteVideo) {
        return this.webcamVideoOutputStream.playVideo(videoUrl, loop, muteVideo);
    }

    async playVideoWithBlobUrl(videoUrl, loop, muteVideo) {
        return this.webcamVideoOutputStream.playVideoWithBlobUrl(videoUrl, loop, muteVideo);
    }

    /**
     * Play raw PCM audio data through the virtual microphone.
     *
     * This version immediately enqueues chunks and lets a queue processor
     * build/schedule AudioBuffers, avoiding per-call scheduling jitter.
     *
     * @param {Int16Array|Float32Array|Array<number>|TypedArray} pcmData
     * @param {number} [sampleRate=44100]
     * @param {number} [numChannels=1]
     */
    async playPCMAudio(pcmData, sampleRate = 44100, numChannels = 1) {
        this._createSourceAudioTrack();
        this.ensureMicOn();

        // Update properties if they've changed
        if (this.sampleRate !== sampleRate || this.numChannels !== numChannels) {
            this.sampleRate = sampleRate;
            this.numChannels = numChannels;
        }

        // Convert Int16 PCM data to Float32 with proper scaling
        let audioData;
        if (pcmData instanceof Float32Array) {
            audioData = pcmData;
        } else {
            // Create a Float32Array of the same length
            audioData = new Float32Array(pcmData.length);
            // Scale Int16 values (-32768 to 32767) to Float32 range (-1.0 to 1.0)
            for (let i = 0; i < pcmData.length; i++) {
                // Division by 32768.0 scales the range correctly
                audioData[i] = pcmData[i] / 32768.0;
            }
        }

        const duration = audioData.length / (numChannels * sampleRate);

        this.audioQueue.push({
            data: audioData,
            duration,
        });

        // If we had a pending mic-off timer, cancel it – new audio is coming
        if (this.turnOffMicTimeout) {
            clearTimeout(this.turnOffMicTimeout);
            this.turnOffMicTimeout = null;
        }

        // Start processing if not already in progress
        if (!this.isPlayingAudioQueue) {
            this._processAudioQueue();
        }
    }

    _processAudioQueue() {
        if (this.audioQueue.length === 0) {
            this.isPlayingAudioQueue = false;
    
            // Delay turning off the mic by 2 seconds, only if queue stays empty
            if (this.turnOffMicTimeout) {
                clearTimeout(this.turnOffMicTimeout);
            }
            this.turnOffMicTimeout = setTimeout(() => {
                // A media stream that is still audible keeps the mic on
                if (this.audioQueue.length === 0 && !this.audioFollower?.micOn) {
                    this.disableMic();
                }
            }, 2000);
    
            return;
        }
    
        this.isPlayingAudioQueue = true;
    
        const currentTime = this.audioContext.currentTime;
        if (!this.nextPlayTime || this.nextPlayTime < currentTime) {
            // Catch up if we've fallen behind
            this.nextPlayTime = currentTime;
        }
    
        const { data, duration } = this.audioQueue.shift();
    
        const frames = data.length / this.numChannels;
        const audioBuffer = this.audioContext.createBuffer(
            this.numChannels,
            frames,
            this.sampleRate
        );
    
        if (this.numChannels === 1) {
            const channelData = audioBuffer.getChannelData(0);
            channelData.set(data);
        } else {
            for (let ch = 0; ch < this.numChannels; ch++) {
                const channelData = audioBuffer.getChannelData(ch);
                for (let i = 0; i < frames; i++) {
                    channelData[i] = data[i * this.numChannels + ch];
                }
            }
        }
    
        const source = this.audioContext.createBufferSource();
        source.buffer = audioBuffer;
        source.connect(this.gainNode); // -> gain node -> mic track
    
        source.start(this.nextPlayTime);
        this.nextPlayTime += duration;
    
        // Schedule the next queue processing a bit before the scheduled end
        const timeUntilNextProcessMs =
            (this.nextPlayTime - currentTime) * 1000 * 0.8;
    
        setTimeout(
            () => this._processAudioQueue(),
            Math.max(0, timeUntilNextProcessMs)
        );
    }

    getAudioContextDestination() {
        return this.audioContext?.destination;
    }

    botOutputMediaStreamIsReady() {
        return this.botOutputMediaStream.getVideoTracks().length > 0 && this.botOutputMediaStream.getAudioTracks().length > 0;
    }

    setBotOutputMediaStream(mediaStream) {
        this.botOutputMediaStream = mediaStream;
    }

    async playBotOutputMediaStream(outputDestination) {
        this.botOutputMediaStreamOutputDestination = outputDestination;

        if (!this.botOutputMediaStreamIsReady()) {
            // Add interval to check if the bot output media stream is ready
            
            if (!this.botOutputMediaStreamIsReadyInterval)
                this.botOutputMediaStreamIsReadyInterval = setInterval(() => {
                    if (this.botOutputMediaStreamIsReady()) {
                        this.playBotOutputMediaStream(this.botOutputMediaStreamOutputDestination);
                    }
                }, 1000);
            return;
        }

        if (this.botOutputMediaStreamIsReadyInterval)
            clearInterval(this.botOutputMediaStreamIsReadyInterval);

        if (outputDestination === "screenshare") {
            return this.screenShareVideoOutputStream.playMediaStream(this.botOutputMediaStream);
        } else {
            return this.webcamVideoOutputStream.playMediaStream(this.botOutputMediaStream);
        }
    }

    async stopBotOutputMediaStream() {
        if (this.botOutputMediaStreamOutputDestination === "screenshare") {
            return this.screenShareVideoOutputStream.stopMediaStream();
        } else {
            return this.webcamVideoOutputStream.stopMediaStream();
        }
    }

    isReadyForWebpageStreamer() {
        return !!window.styleManager.getMeetingAudioStream();
    }

    async getBotOutputPeerConnectionOffer() {
        try
        {
            // 2) Create the RTCPeerConnection
            this.botOutputPeerConnection = new RTCPeerConnection();
        
            // 3) Receive the server's *video* and *audio*
            this.botOutputMediaStream = new MediaStream();
            this.botOutputPeerConnection.ontrack = (ev) => {
                this.botOutputMediaStream.addTrack(ev.track);
            };
        
            // We still want to receive the server's video
            this.botOutputPeerConnection.addTransceiver('video', { direction: 'recvonly' });
        
            // ❗ Instead of recvonly audio, we now **send** our mic upstream:
            const meetingAudioStream = window.styleManager.getMeetingAudioStream();
            for (const track of meetingAudioStream.getAudioTracks()) {
                this.botOutputPeerConnection.addTrack(track, meetingAudioStream);
            }
        
            // Create/POST offer → set remote answer
            const offer = await this.botOutputPeerConnection.createOffer();
            await this.botOutputPeerConnection.setLocalDescription(offer);
            return { sdp: this.botOutputPeerConnection.localDescription.sdp, type: this.botOutputPeerConnection.localDescription.type };
        }
        catch (e) {
            return { error: e.message };
        }
    }

    async startBotOutputPeerConnection(offerResponse) {
        await this.botOutputPeerConnection.setRemoteDescription(offerResponse);
        
        // Start latency measurement for the bot output peer connection
        this.startLatencyMeter(this.botOutputPeerConnection, "bot-output");
    }

    startLatencyMeter(pc, label="rx") {
        setInterval(async () => {
            const stats = await pc.getStats();
            let rtt_ms = 0, jb_a_ms = 0, jb_v_ms = 0, dec_v_ms = 0;

            stats.forEach(r => {
                if (r.type === 'candidate-pair' && r.state === 'succeeded' && r.nominated) {
                    rtt_ms = (r.currentRoundTripTime || 0) * 1000;
                }
                if (r.type === 'inbound-rtp' && r.kind === 'audio') {
                    const d = (r.jitterBufferDelay || 0);
                    const n = (r.jitterBufferEmittedCount || 1);
                    jb_a_ms = (d / n) * 1000;
                }
                if (r.type === 'inbound-rtp' && r.kind === 'video') {
                    const d = (r.jitterBufferDelay || 0);
                    const n = (r.jitterBufferEmittedCount || 1);
                    jb_v_ms = (d / n) * 1000;
                    dec_v_ms = ((r.totalDecodeTime || 0) / (r.framesDecoded || 1)) * 1000;
                }
            });

            const est_audio_owd = (rtt_ms / 2) + jb_a_ms;
            const est_video_owd = (rtt_ms / 2) + jb_v_ms + dec_v_ms;

            const logStatement = `[${label}] est one-way: audio≈${est_audio_owd|0}ms, video≈${est_video_owd|0}ms  (rtt=${rtt_ms|0}, jb_a=${jb_a_ms|0}, jb_v=${jb_v_ms|0}, dec_v=${dec_v_ms|0})`;
            console.log(logStatement);
            window.ws.sendJson({
                type: 'BOT_OUTPUT_PEER_CONNECTION_STATS',
                logStatement: logStatement
            });
        }, 60000);
    }
}
// The bot redraws a static image only once a second, which the encoders handle badly. This checks the webcam's
// senders every second and works around it in up to three ways, each enabled by a BotOutputManager option:
//
// burstRedrawOnKeyframe: When the encoder sends a new keyframe (when the bot joins, when the platform changes the
// resolution it wants, after packet loss), the keyframe starts out heavily compressed and the encoder sharpens it
// a little with each following frame, so at 1 fps the image stays blurry for up to a minute. So when the encoder
// sends a new keyframe, redraw the image at 30 fps for a few seconds.
//
// maintainResolution: When Chrome's first bandwidth estimate in a call is low, it lowers the resolution of the
// webcam video, and only raises it again after about 60 frames, which takes a minute at 1 fps. For a static image,
// resolution matters more than frame rate, so while one is showing, tell Chrome to lower the frame rate instead.
//
// doubleLayerResolution: The platform sends the webcam as several simulcast layers of different sizes and only turns
// on the layers that viewers ask for. A viewer with the bot in a small tile, such as a 6-person Zoom gallery, asks
// for the smallest layer (320x160 from our 1280x640 canvas). The platform's server forwards a layer without looking
// at its size, so while a static image is showing, encode each layer at twice the width and height the platform
// sets. The layer's bitrate limit stays the same, which is plenty for a static image at 1 fps.
class StaticImageWebcamEncoderTuner {
    static POLL_INTERVAL_MS = 1000;
    static ERROR_REPORT_INTERVAL_MS = 60000;

    constructor({ webcamVideoOutputStream, getPeerConnections, burstRedrawOnKeyframe, maintainResolution, doubleLayerResolution }) {
        this.webcamVideoOutputStream = webcamVideoOutputStream;
        this.getPeerConnections = getPeerConnections;
        this.burstRedrawOnKeyframe = burstRedrawOnKeyframe;
        this.maintainResolution = maintainResolution;
        this.doubleLayerResolution = doubleLayerResolution;
        // sender -> the scaleResolutionDownBy of each encoding, as the platform last set them
        this.platformScalesBySender = new Map();
        if (doubleLayerResolution)
            this.interceptSetParameters();
        // outbound-rtp stats id -> "keyFramesEncoded/frameWidth/frameHeight" at the last poll
        this.encoderStateByStream = new Map();
        // sender -> its degradationPreference before we changed it
        this.originalDegradationPreferenceBySender = new Map();
        this.lastErrorReportedAt = null;

        setInterval(() => {
            this.poll().catch((error) => this.reportError(error));
        }, StaticImageWebcamEncoderTuner.POLL_INTERVAL_MS);
    }

    async poll() {
        const showingStaticImage = !!this.webcamVideoOutputStream.imageRedrawInterval;
        const webcamSenders = this.getWebcamSenders();
        if (this.burstRedrawOnKeyframe && showingStaticImage)
            await this.burstOnNewKeyframe(webcamSenders);
        if (this.maintainResolution)
            await this.updateDegradationPreference(webcamSenders, showingStaticImage);
        if (this.doubleLayerResolution)
            await this.updateLayerResolution(showingStaticImage);
    }

    isWebcamSender(sender) {
        const webcamTrackLabel = this.webcamVideoOutputStream.sourceVideoTrack?.label;
        return !!webcamTrackLabel && sender.track?.kind === 'video' && sender.track.label === webcamTrackLabel;
    }

    getWebcamSenders() {
        // The platforms send clones of the bot's webcam track (see BotOutputManager), and clones keep the source track's label.
        const webcamTrackLabel = this.webcamVideoOutputStream.sourceVideoTrack?.label;
        if (!webcamTrackLabel)
            return [];

        const webcamSenders = [];
        for (const peerConnection of this.getPeerConnections?.() ?? []) {
            if (peerConnection.connectionState === 'closed')
                continue;
            for (const sender of peerConnection.getSenders()) {
                if (sender.track?.kind === 'video' && sender.track.readyState === 'live' && sender.track.label === webcamTrackLabel)
                    webcamSenders.push(sender);
            }
        }
        return webcamSenders;
    }

    async burstOnNewKeyframe(webcamSenders) {
        let sawNewKeyframe = false;
        for (const sender of webcamSenders) {
            const stats = await sender.getStats();
            stats.forEach((stat) => {
                if (stat.type !== 'outbound-rtp' || !stat.keyFramesEncoded)
                    return;
                // When the resolution changes, Chrome restarts the encoder, which sends a new keyframe but resets
                // keyFramesEncoded to 1. So look for any change, not just an increase.
                const encoderState = `${stat.keyFramesEncoded}/${stat.frameWidth}/${stat.frameHeight}`;
                if (encoderState !== this.encoderStateByStream.get(stat.id))
                    sawNewKeyframe = true;
                this.encoderStateByStream.set(stat.id, encoderState);
            });
        }

        if (sawNewKeyframe)
            this.webcamVideoOutputStream.burstImageRedraw();
    }

    // Wraps setParameters so the platform's own changes to the webcam's layers are seen, and doubled while a static image is showing
    interceptSetParameters() {
        const tuner = this;
        const originalSetParameters = RTCRtpSender.prototype.setParameters;
        this.originalSetParameters = originalSetParameters;
        RTCRtpSender.prototype.setParameters = function (parameters, ...rest) {
            if (tuner.isWebcamSender(this) && parameters?.encodings) {
                tuner.platformScalesBySender.set(this, parameters.encodings.map((encoding) => encoding.scaleResolutionDownBy));
                tuner.applyLayerScales(parameters, tuner.platformScalesBySender.get(this), !!tuner.webcamVideoOutputStream.imageRedrawInterval);
            }
            return originalSetParameters.call(this, parameters, ...rest);
        };
    }

    // Sets each encoding's scaleResolutionDownBy to the platform's value, or half of it (at least 1) when doubling.
    // Returns whether anything changed.
    applyLayerScales(parameters, platformScales, double) {
        let changed = false;
        parameters.encodings.forEach((encoding, index) => {
            const platformScale = platformScales[index];
            if (platformScale === undefined)
                return;
            const scale = double ? Math.max(1, platformScale / 2) : platformScale;
            if (encoding.scaleResolutionDownBy !== scale) {
                encoding.scaleResolutionDownBy = scale;
                changed = true;
            }
        });
        return changed;
    }

    // The platform only calls setParameters when its layers change, so switch between doubled and the platform's
    // sizes here when a static image starts or stops showing
    async updateLayerResolution(showingStaticImage) {
        for (const [sender, platformScales] of this.platformScalesBySender) {
            if (sender.track?.readyState !== 'live') {
                this.platformScalesBySender.delete(sender);
                continue;
            }
            const parameters = sender.getParameters();
            if (parameters.encodings.length !== platformScales.length)
                continue;
            if (this.applyLayerScales(parameters, platformScales, showingStaticImage))
                await this.originalSetParameters.call(sender, parameters);
        }
    }

    async updateDegradationPreference(webcamSenders, showingStaticImage) {
        for (const sender of webcamSenders) {
            const parameters = sender.getParameters();
            if (showingStaticImage) {
                // The platform can reset the sender's parameters, so check every time
                if (parameters.degradationPreference === 'maintain-resolution')
                    continue;
                if (!this.originalDegradationPreferenceBySender.has(sender))
                    this.originalDegradationPreferenceBySender.set(sender, parameters.degradationPreference);
                parameters.degradationPreference = 'maintain-resolution';
            } else {
                if (!this.originalDegradationPreferenceBySender.has(sender))
                    continue;
                // Chrome behaves as 'balanced' when degradationPreference is not set
                parameters.degradationPreference = this.originalDegradationPreferenceBySender.get(sender) ?? 'balanced';
                this.originalDegradationPreferenceBySender.delete(sender);
            }
            await sender.setParameters(parameters);
        }
    }

    // Reports errors at most once a minute, since poll runs every second
    reportError(error) {
        const now = Date.now();
        if (this.lastErrorReportedAt !== null && now - this.lastErrorReportedAt < StaticImageWebcamEncoderTuner.ERROR_REPORT_INTERVAL_MS)
            return;
        this.lastErrorReportedAt = now;
        window.ws?.sendJson({ type: 'StaticImageWebcamEncoderTunerError', error: error?.message || String(error) });
    }
}

// Tells the adapter that captions are being generated, so it can check that per-participant audio is being captured while people speak.
// Only sends whether a caption was seen, not the caption itself, and at most once a minute.
class CaptionActivityReporter {
    static THROTTLE_MS = 60000;

    constructor() {
        this.lastSentAt = null;
        this.lastErrorReportedAt = null;
    }

    // A failure here must never get in the way of caption processing, so it is caught and reported, at most once a minute
    captionReceived(deviceId) {
        try {
            if (!window.initialData?.sendCaptionActivity) {
                return;
            }

            // Per-participant audio isn't sent until media sending is enabled (e.g. a Zoom web bot waiting for recording permission),
            // so captions seen before then don't mean audio capture has failed
            if (!window.ws?.mediaSendingEnabled) {
                return;
            }

            // The bot's own speech isn't in the per-participant audio, so its captions say nothing about whether that audio is being captured
            const user = window.userManager?.getUserByDeviceId?.(deviceId);
            if (user?.isCurrentUser) {
                return;
            }

            const now = Date.now();
            if (this.lastSentAt !== null && now - this.lastSentAt < CaptionActivityReporter.THROTTLE_MS) {
                return;
            }
            this.lastSentAt = now;

            window.ws?.sendJson({ type: 'CaptionActivity' });
        } catch (error) {
            this.reportError(error);
        }
    }

    reportError(error) {
        try {
            const now = Date.now();
            if (this.lastErrorReportedAt !== null && now - this.lastErrorReportedAt < CaptionActivityReporter.THROTTLE_MS) {
                return;
            }
            this.lastErrorReportedAt = now;
            window.ws?.sendJson({ type: 'CaptionActivityReporterError', error: error?.message || String(error) });
        } catch (_) {
            // Nothing else to do if the error can't be reported
        }
    }
}

window.captionActivityReporter = new CaptionActivityReporter();
