// Real per participant audio for Teams.
//
// Normally Teams sends one mixed audio stream, and we attribute each piece of it to whoever is speaking, so overlapping
// speech can't be separated. Here we make Teams ask for the codec it uses for spatial audio (MUCH), which carries up to 7
// speakers as separate streams. Teams decodes it with WASM and writes each speaker to one of a fixed set of tracks, which
// we call slots. It tells us which speaker's source id is currently in each slot.
//
// If the server doesn't agree to the codec, Teams uses Opus and the code in teams_chromedriver_payload.js works as usual.

// Converts mono audio to a higher sample rate with a windowed sinc filter. Remembers the end of the previous frame, so
// there are no clicks between frames.
class SpatialAudioResampler {
    static halfLength = 16;

    constructor(inputSampleRate, outputSampleRate) {
        const length = 2 * SpatialAudioResampler.halfLength;
        this.inputSampleRate = inputSampleRate;
        this.outputSampleRate = outputSampleRate;
        this.history = new Float32Array(length);

        // The position of an output sample between two input samples only takes a few different values. Make a filter for each.
        const greatestCommonDivisor = (a, b) => (b === 0 ? a : greatestCommonDivisor(b, a % b));
        const divisor = greatestCommonDivisor(inputSampleRate, outputSampleRate);
        this.numberOfPhases = outputSampleRate / divisor;
        this.step = inputSampleRate / divisor;
        this.filters = [];
        for (let phase = 0; phase < this.numberOfPhases; phase++) {
            const filter = new Float32Array(length);
            let sum = 0;
            for (let i = 0; i < length; i++) {
                const distance = i - (SpatialAudioResampler.halfLength - 1) - phase / this.numberOfPhases;
                const sinc = distance === 0 ? 1 : Math.sin(Math.PI * distance) / (Math.PI * distance);
                const window = 0.5 + 0.5 * Math.cos(Math.PI * distance / SpatialAudioResampler.halfLength);
                filter[i] = sinc * window;
                sum += filter[i];
            }
            this.filters.push(filter.map(value => value / sum));
        }
    }

    // Forgets the previous frame. Used when the next frame does not directly follow it.
    reset() {
        this.history.fill(0);
    }

    // Returns null if the frame isn't a whole number of samples at the output rate
    process(input) {
        const outputLength = input.length * this.outputSampleRate / this.inputSampleRate;
        if (!Number.isInteger(outputLength))
            return null;

        const length = this.history.length;
        const samples = new Float32Array(length + input.length);
        samples.set(this.history);
        samples.set(input, length);

        const output = new Float32Array(outputLength);
        for (let i = 0; i < outputLength; i++) {
            const position = i * this.step;
            const start = Math.floor(position / this.numberOfPhases) + 1;
            const filter = this.filters[position % this.numberOfPhases];
            let value = 0;
            for (let j = 0; j < length; j++) {
                value += samples[start + j] * filter[j];
            }
            output[i] = value;
        }

        this.history = samples.slice(-length);
        return output;
    }
}

class SpatialAudioManager {
    static codec = 'MUCHv2';
    static pollIntervalMs = 100;
    // The rate the bot controller expects for Teams. Teams' decoder outputs a lower rate (16000 for MUCH).
    static sampleRate = 48000;
    // Frames are 20 ms. If there's a longer gap than this, the next frame is not a continuation of the previous one.
    static maxFrameGapMs = 60;
    // A frame and the message saying whose it is arrive separately. This is how far apart they can be.
    static sourceMatchToleranceMs = 200;
    static participantLookupIntervalMs = 1000;
    // Used for speech start / stop events
    static speakingRmsThreshold = 0.005;
    static speakingMaxAgeMs = 100;

    constructor() {
        this.interval = null;
        this.errorCount = 0;

        // True while Teams is playing audio from its own decoder, meaning the normal WebRTC track has no audio in it
        this.isActive = false;
        this.hasBeenActive = false;
        this.providers = new WeakMap();
        this.participantLookups = new Map();
        this.lastSpeakingTimes = new Map();
        this.frameQueue = [];
        this.lastDebugInfoSendTime = 0;
        this.resetDebugInfo();

        // Looks enough like an RTCRtpReceiver for ReceiverManager to poll it
        this.receiver = {
            track: { id: 'spatial-audio', readyState: 'live' },
            getContributingSources: () => this.getContributingSources(),
        };
    }

    // Returns false if this isn't the calling config (the relay config comes from the same path).
    static requestInConfig(config) {
        const mediaAgent = config?.SkypeWebMedia?.mediaAgent;
        if (!mediaAgent)
            return false;
        const base = mediaAgent.useInsertableStreamsMultiparty || mediaAgent.useInsertableStreams || {};
        for (const key of ['useInsertableStreams', 'useInsertableStreamsMultiparty']) {
            mediaAgent[key] = {
                ...base,
                audioWasmCodec: {
                    ...base.audioWasmCodec,
                    enable: true,
                    codec: SpatialAudioManager.codec,
                    enableSend: false, // Keep sending Opus
                    requireWorker: false, // Don't fail the call if the decoder can't load
                    wasmHealerPullStrategy: -1, // Other strategies can play the audio without writing it to the slots
                },
            };
        }
        return true;
    }

    start() {
        if (this.interval)
            return;
        window.receiverManager.addReceiver(this.receiver);
        this.interval = setInterval(() => {
            this.runSafely('poll', () => this.poll());
            this.runSafely('processFrameQueue', () => this.processFrameQueue());
        }, SpatialAudioManager.pollIntervalMs);
    }

    runSafely(location, callback) {
        try {
            return callback();
        } catch (error) {
            this.reportError(location, error);
        }
    }

    reportError(location, error) {
        if (this.errorCount % 500 === 0) {
            window.ws?.sendJson({
                type: 'SpatialAudioError',
                location: location,
                error: error?.message || String(error),
                count: this.errorCount,
            });
        }
        this.errorCount++;
    }

    // Deliberately does not call CallManager.setActiveCall(). It caches the first call it finds, so calling it
    // from here could change which call the rest of the payload uses.
    getSessions() {
        const call = window.callManager?.activeCall ?? window.msteamscalling?.deref?.()?.callingService?.getActiveCall?.();
        const mediaSession = call?.mediaSession?.mediaSession;
        // While reconnecting, the current session is the new one but the main session may still be playing
        return [...new Set([mediaSession?.getCurrentSession?.(), mediaSession?.getMainSession?.()])].filter(session => session);
    }

    poll() {
        let isActive = false;
        for (const session of this.getSessions()) {
            const decoder = session.audioCodecManager?.decoder;
            if (!decoder)
                continue;
            if (decoder.stream && session.currentAudioRendererStream === decoder.stream)
                isActive = true;
            const provider = decoder.getUnmixedAudioProvider?.();
            if (provider)
                this.syncProvider(provider);
        }

        if (isActive !== this.isActive) {
            this.isActive = isActive;
            this.hasBeenActive = this.hasBeenActive || isActive;
            window.ws?.sendJson({ type: 'SpatialAudioActiveChange', isActive: isActive });
        }
    }

    syncProvider(provider) {
        let state = this.providers.get(provider);
        if (!state) {
            state = { streams: null, slots: [] };
            this.providers.set(provider, state);
            provider.on('onStreamSourcesUpdated', (sourceIds) => {
                // Teams calls this in the middle of its own handling, so it must not throw
                this.runSafely('handleSourcesUpdated', () => this.handleSourcesUpdated(state, sourceIds));
            });
        }

        // Teams makes a new array when it sets up the streams
        if (state.streams === provider.streams)
            return;
        state.streams = provider.streams;
        state.slots = provider.streams.map(stream => ({
            track: stream.getAudioTracks()[0],
            assignments: [], // {sourceId, startMs, endMs}, oldest first
            resampler: null,
            lastFrameTime: 0,
        }));
        for (const slot of state.slots) {
            // The mixed audio also has to come from here
            window.mixedAudioStreamManager?.addAudioTrack(slot.track);
            this.processTrack(slot);
        }
        window.ws?.sendJson({ type: 'SpatialAudioStreamsAdded', numberOfStreams: state.slots.length });
    }

    // sourceIds has one entry per slot, with 0 for a slot that has no audio. It is empty if there is no audio at all.
    handleSourcesUpdated(state, sourceIds) {
        const now = Date.now();
        state.slots.forEach((slot, index) => {
            const sourceId = (sourceIds[index] ?? 0) >>> 0;
            const last = slot.assignments.at(-1);
            const currentSourceId = last && last.endMs === null ? last.sourceId : 0;
            if (sourceId === currentSourceId)
                return;
            if (currentSourceId)
                last.endMs = now;
            if (sourceId)
                slot.assignments.push({ sourceId: sourceId, startMs: now, endMs: null });
            if (slot.assignments.length > 200)
                slot.assignments.shift();
        });
        const activeSourceIds = sourceIds.filter(sourceId => sourceId !== 0);
        this.debugInfo.maxSimultaneousSources = Math.max(this.debugInfo.maxSimultaneousSources, activeSourceIds.length);
    }

    // Returns the source that was in the slot at the given time. If there wasn't one, uses the closest one in time. That is
    // safe because Teams won't give a slot to a new source until this thread has handled the message that freed it.
    getSourceId(slot, timestampMs) {
        let closest = null;
        let closestDistanceMs = Infinity;
        for (const assignment of slot.assignments) {
            const endMs = assignment.endMs ?? Infinity;
            const distanceMs = Math.max(assignment.startMs - timestampMs, timestampMs - endMs, 0);
            if (distanceMs < closestDistanceMs) {
                closest = assignment;
                closestDistanceMs = distanceMs;
            }
        }
        return closestDistanceMs <= SpatialAudioManager.sourceMatchToleranceMs ? closest.sourceId : null;
    }

    getParticipantId(sourceId) {
        const now = Date.now();
        const previousLookup = this.participantLookups.get(sourceId);
        if (previousLookup && now - previousLookup.timestampMs < SpatialAudioManager.participantLookupIntervalMs)
            return previousLookup.participantId;

        const [participantId] = window.callManager.getSpeakingParticipantIds([{ source: sourceId }]);
        // If they just left, we still want to send what they said right before that
        const resolvedParticipantId = participantId ?? previousLookup?.participantId ?? null;
        this.participantLookups.set(sourceId, { participantId: resolvedParticipantId, timestampMs: now });
        return resolvedParticipantId;
    }

    async processTrack(slot) {
        try {
            const reader = new MediaStreamTrackProcessor({ track: slot.track, maxBufferSize: 50 }).readable.getReader();
            while (true) {
                const { value: frame, done } = await reader.read();
                if (done)
                    break;
                try {
                    this.handleFrame(slot, frame);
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

    handleFrame(slot, frame) {
        this.debugInfo.framesReceived++;
        const format = `${frame.sampleRate}Hz ${frame.numberOfChannels}ch ${frame.numberOfFrames} samples`;
        this.debugInfo.frameFormats[format] = (this.debugInfo.frameFormats[format] ?? 0) + 1;

        const audioData = new Float32Array(frame.numberOfFrames);
        const channelData = new Float32Array(frame.numberOfFrames);
        for (let channel = 0; channel < frame.numberOfChannels; channel++) {
            frame.copyTo(channelData, { planeIndex: channel, format: 'f32-planar' });
            for (let i = 0; i < audioData.length; i++) {
                audioData[i] += channelData[i] / frame.numberOfChannels;
            }
        }

        let sumOfSquares = 0;
        for (const value of audioData) {
            sumOfSquares += value * value;
        }
        // If the audio data is all zeros, then we don't want to send it
        if (sumOfSquares === 0)
            return;

        const now = Date.now();
        const resampledAudioData = this.resample(slot, audioData, frame.sampleRate, now);
        if (!resampledAudioData) {
            this.debugInfo.framesWithUnsupportedFormat++;
            return;
        }

        if (Math.sqrt(sumOfSquares / audioData.length) > SpatialAudioManager.speakingRmsThreshold) {
            const sourceId = this.getSourceId(slot, now);
            if (sourceId)
                this.lastSpeakingTimes.set(sourceId, now);
        }

        if (window.initialData.sendPerParticipantAudio)
            this.frameQueue.push({ slot: slot, audioData: resampledAudioData, audioArrivalTime: now });
    }

    // Returns null if the audio can't be converted to the rate the bot controller expects
    resample(slot, audioData, sampleRate, now) {
        if (sampleRate === SpatialAudioManager.sampleRate)
            return audioData;
        // The resampler only goes up
        if (sampleRate > SpatialAudioManager.sampleRate)
            return null;

        if (slot.resampler?.inputSampleRate !== sampleRate)
            slot.resampler = new SpatialAudioResampler(sampleRate, SpatialAudioManager.sampleRate);
        else if (now - slot.lastFrameTime > SpatialAudioManager.maxFrameGapMs)
            slot.resampler.reset();
        slot.lastFrameTime = now;
        return slot.resampler.process(audioData);
    }

    // Waits the same amount of time as the Opus path, because the bot controller subtracts it from utterance timestamps.
    processFrameQueue() {
        const latencyMs = window.teamsInitialData.perParticipantAudioUtteranceDelayMs;
        while (this.frameQueue.length > 0 && Date.now() - this.frameQueue[0].audioArrivalTime >= latencyMs) {
            const { slot, audioData, audioArrivalTime } = this.frameQueue.shift();
            const sourceId = this.getSourceId(slot, audioArrivalTime);
            if (!sourceId) {
                this.debugInfo.framesWithoutSource++;
                continue;
            }
            const participantId = this.getParticipantId(sourceId);
            if (!participantId) {
                this.debugInfo.framesWithoutParticipant++;
                continue;
            }
            window.ws.sendPerParticipantAudio(participantId, audioData);
            this.debugInfo.framesSent++;
            this.debugInfo.framesSentPerSource[sourceId] = (this.debugInfo.framesSentPerSource[sourceId] ?? 0) + 1;
        }

        if (this.debugInfo.framesReceived > 0 && Date.now() - this.lastDebugInfoSendTime >= 10000) {
            this.lastDebugInfoSendTime = Date.now();
            window.ws?.sendJson({ type: 'SpatialAudioDebugInfo', debugInfo: this.debugInfo });
            this.resetDebugInfo();
        }
    }

    resetDebugInfo() {
        this.debugInfo = {
            framesReceived: 0,
            framesSent: 0,
            framesSentPerSource: {},
            framesWithoutSource: 0,
            framesWithoutParticipant: 0,
            framesWithUnsupportedFormat: 0,
            frameFormats: {},
            maxSimultaneousSources: 0,
        };
    }

    // Called by ReceiverManager. Must never throw, because that would also stop it polling the real receivers.
    getContributingSources() {
        const now = Date.now();
        return [...this.lastSpeakingTimes]
            .filter(([sourceId, timestampMs]) => now - timestampMs <= SpatialAudioManager.speakingMaxAgeMs)
            .map(([sourceId]) => ({ source: sourceId, timestamp: now }));
    }

    // Called a little after the call connects
    reportStatus() {
        const audioCodecManager = this.getSessions()[0]?.audioCodecManager;
        window.ws?.sendJson({
            type: 'SpatialAudioStatus',
            isActive: this.isActive,
            hasBeenActive: this.hasBeenActive,
            isEnabled: audioCodecManager?.isEnabled ?? null,
            // codec is MUCHv2 if Teams asked for it, and disabledRemotely is true if the server refused
            codecContext: audioCodecManager?.codecContext ?? null,
        });
    }
}

if (window.teamsInitialData?.useSpatialAudio) {
    window.spatialAudioManager = new SpatialAudioManager();
    window.spatialAudioManager.start();
}
