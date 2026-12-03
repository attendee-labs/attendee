// Teams sometimes receives meeting audio with a proprietary codec (SATIN) instead of Opus. When that
// happens Teams decodes the audio itself with WASM, so the WebRTC track that the main Teams payload
// captures has no audio in it, and its receiver has no contributing sources.
//
// This file captures Teams' decoded audio while Teams is playing it. It is loaded after
// teams_chromedriver_payload.js and deliberately shares no code with the WebRTC audio path there. It
// does nothing unless Teams switches to its own decoder.
class SatinAudioManager {
    static pollIntervalMs = 100;
    // How long the last known contributing sources stay valid once the decoder stops getting packets
    static contributingSourcesMaxAgeMs = 200;

    constructor() {
        this.interval = null;
        this.errorTicker = 0;

        // What we are currently capturing. All null unless Teams is playing audio from its own decoder.
        this.decoder = null;
        this.stream = null;
        this.track = null;
        this.mixedAudioSourceNode = null;

        // Looks enough like an RTCRtpReceiver for ReceiverManager to poll it
        this.receiver = {
            track: { id: 'satin-audio', readyState: 'live' },
            getContributingSources: () => this.getContributingSources(),
        };
        this.lastPushCount = null;
        this.lastPushCountChangeTime = 0;

        this.audioDataQueue = [];
        this.queueProcessingInterval = null;
        this.lastAudioFormat = null;
        this.isNonSilent = false;
        this.lastDebugInfoSendTime = 0;
        this.resetDebugInfo();
    }

    start() {
        if (this.interval)
            return;
        this.interval = setInterval(() => {
            try {
                this.poll();
            } catch (error) {
                this.reportError('poll', error);
            }
        }, SatinAudioManager.pollIntervalMs);
    }

    reportError(location, error) {
        if (this.errorTicker % 500 === 0) {
            window.ws?.sendJson({
                type: 'SatinAudioError',
                location: location,
                error: error?.message || String(error),
                count: this.errorTicker,
            });
        }
        this.errorTicker++;
    }

    // Deliberately does not call CallManager.setActiveCall(). It caches the first call it finds, so calling it
    // from here could change which call the rest of the payload uses.
    findCall() {
        return window.callManager?.activeCall
            ?? window.msteamscalling?.deref?.()?.callingService?.getActiveCall?.()
            ?? null;
    }

    // Returns the decoder whose output Teams is playing right now, or null if Teams is using WebRTC audio.
    findActiveDecoder() {
        const mediaSession = this.findCall()?.mediaSession?.mediaSession;
        // While reconnecting, the current session is the new one but the main session may still be playing
        const sessions = [mediaSession?.getCurrentSession?.(), mediaSession?.getMainSession?.()];
        for (const session of sessions) {
            const decoder = session?.audioCodecManager?.decoder;
            if (decoder?.stream && session.currentAudioRendererStream === decoder.stream)
                return decoder;
        }
        return null;
    }

    poll() {
        const decoder = this.findActiveDecoder();
        const stream = decoder?.stream ?? null;

        if (stream !== this.stream) {
            this.detach();
            if (stream)
                this.attach(decoder, stream);
        }

        if (this.stream)
            this.connectToMixedAudio();
    }

    attach(decoder, stream) {
        const originalTrack = stream.getAudioTracks()[0];
        if (!originalTrack)
            return;

        this.decoder = decoder;
        this.stream = stream;
        // Use a clone so that stopping ours never stops the track Teams is playing
        this.track = originalTrack.clone();
        this.lastPushCount = null;

        window.ws?.sendJson({
            type: 'SatinAudioStarted',
            codec: decoder.codec,
            trackId: this.track.id,
        });

        // While this marker is present, the WebRTC audio handler drops all-zero frames. Without it, a call that
        // moved from Opus to SATIN would have the WebRTC track's silence interleaved with the SATIN audio.
        globalAudioQueueIntervalsSet.add(this);

        if (window.initialData.sendPerParticipantAudio) {
            window.receiverManager?.addReceiver(this.receiver);
            this.startQueueProcessing();
            this.processTrack(this.track);
        }
        else if (window.initialData.recordParticipantSpeechStartStopEvents) {
            window.receiverManager?.addReceiver(this.receiver);
        }
    }

    detach() {
        if (!this.stream)
            return;

        window.ws?.sendJson({
            type: 'SatinAudioStopped',
            trackId: this.track.id,
        });

        globalAudioQueueIntervalsSet.delete(this);
        this.mixedAudioSourceNode?.disconnect();
        this.mixedAudioSourceNode = null;
        this.track.stop();
        this.track = null;
        this.stream = null;
        this.decoder = null;
    }

    // Retried on every poll because the mixed audio graph is not created until recording starts
    connectToMixedAudio() {
        const audioContext = window.mixedAudioStreamManager?.audioContext;
        const destination = window.mixedAudioStreamManager?.destination;
        if (this.mixedAudioSourceNode || !audioContext || !destination)
            return;

        this.mixedAudioSourceNode = audioContext.createMediaStreamSource(new MediaStream([this.track]));
        this.mixedAudioSourceNode.connect(destination);
        window.ws?.sendJson({
            type: 'SatinAudioAddedToMeetingAudioStream',
            trackId: this.track.id,
        });
    }

    // Called by ReceiverManager. Must never throw, because that would also stop it polling the real receivers.
    getContributingSources() {
        try {
            if (!this.decoder)
                return [];

            const now = Date.now();

            // The decoder only updates its sources when a packet arrives, so use its packet counter to tell
            // whether they are current.
            const pushCount = this.decoder.getStatsProvider().getDecoderStats().pushCount;
            if (pushCount !== this.lastPushCount) {
                // The first reading tells us nothing about whether packets are arriving now
                if (this.lastPushCount !== null)
                    this.lastPushCountChangeTime = now;
                this.lastPushCount = pushCount;
            }
            if (now - this.lastPushCountChangeTime > SatinAudioManager.contributingSourcesMaxAgeMs)
                return [];

            return this.decoder.contributingSources.map(source => ({ source: source, timestamp: now }));
        } catch (error) {
            this.reportError('getContributingSources', error);
            return [];
        }
    }

    resetDebugInfo() {
        this.debugInfo = {
            framesWithoutDominantSpeaker: 0,
            framesWithDominantSpeaker: 0,
            totalFrames: 0,
        };
    }

    // Keeps running after SATIN stops, so that audio which is already queued still gets sent
    startQueueProcessing() {
        if (this.queueProcessingInterval)
            return;
        this.queueProcessingInterval = setInterval(() => {
            try {
                this.processAudioQueue();
            } catch (error) {
                this.reportError('processAudioQueue', error);
            }
        }, 100);
    }

    processAudioQueue() {
        const latencyMs = window.teamsInitialData.perParticipantAudioUtteranceDelayMs;
        while (this.audioDataQueue.length > 0 && Date.now() - this.audioDataQueue[0].audioArrivalTime >= latencyMs) {
            const { audioData, audioArrivalTime } = this.audioDataQueue.shift();
            const dominantSpeakerId = dominantSpeakerManager.getSpeakerIdForTimestampMsUsingSpeechIntervals(audioArrivalTime);

            this.debugInfo.totalFrames++;
            if (dominantSpeakerId) {
                window.ws.sendPerParticipantAudio(dominantSpeakerId, audioData);
                this.debugInfo.framesWithDominantSpeaker++;
            }
            else {
                this.debugInfo.framesWithoutDominantSpeaker++;
            }
        }

        if (this.debugInfo.totalFrames > 0 && Date.now() - this.lastDebugInfoSendTime >= 10000) {
            this.lastDebugInfoSendTime = Date.now();
            window.ws?.sendJson({
                type: 'SatinAudioDebugInfo',
                debugInfo: this.debugInfo,
            });
            this.resetDebugInfo();
        }
    }

    async processTrack(track) {
        try {
            const reader = new MediaStreamTrackProcessor({ track: track }).readable.getReader();
            while (true) {
                const { value: frame, done } = await reader.read();
                if (done)
                    break;
                try {
                    // Ignore frames from a track we have since moved off of
                    if (track === this.track)
                        this.handleFrame(frame);
                } catch (error) {
                    this.reportError('handleFrame', error);
                } finally {
                    frame.close();
                }
            }
        } catch (error) {
            this.reportError('processTrack', error);
        }
    }

    handleFrame(frame) {
        const numChannels = frame.numberOfChannels;
        const numSamples = frame.numberOfFrames;
        const audioData = new Float32Array(numSamples);
        const channelData = new Float32Array(numSamples);

        // Average all channels together to create mono output
        for (let channel = 0; channel < numChannels; channel++) {
            frame.copyTo(channelData, { planeIndex: channel, format: 'f32-planar' });
            for (let i = 0; i < numSamples; i++) {
                audioData[i] += channelData[i] / numChannels;
            }
        }

        const currentFormat = {
            numberOfChannels: 1,
            originalNumberOfChannels: numChannels,
            numberOfFrames: numSamples,
            sampleRate: frame.sampleRate,
            format: frame.format,
            duration: frame.duration,
        };
        if (JSON.stringify(currentFormat) !== JSON.stringify(this.lastAudioFormat)) {
            this.lastAudioFormat = currentFormat;
            window.ws?.sendJson({
                type: 'AudioFormatUpdate',
                format: currentFormat,
            });
        }

        // Like the WebRTC path, send nothing until there has been some non-silent audio, then send everything.
        if (!this.isNonSilent) {
            if (!audioData.some(value => value !== 0))
                return;
            this.isNonSilent = true;
            window.ws?.sendJson({
                type: 'SatinAudioIsNonSilent',
                trackId: this.track.id,
            });
        }

        this.audioDataQueue.push({
            audioArrivalTime: Date.now(),
            audioData: audioData,
        });
    }
}

const satinAudioManager = new SatinAudioManager();
window.satinAudioManager = satinAudioManager;
satinAudioManager.start();
