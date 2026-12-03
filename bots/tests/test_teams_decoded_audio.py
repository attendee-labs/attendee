import tempfile
from pathlib import Path

from django.test import SimpleTestCase
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.support.ui import WebDriverWait


class TestTeamsDecodedAudio(SimpleTestCase):
    def setUp(self):
        options = webdriver.ChromeOptions()
        for arg in ("--headless=new", "--no-sandbox", "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required"):
            options.add_argument(arg)
        self.driver = webdriver.Chrome(options=options, service=Service("/usr/local/bin/chromedriver"))
        self.addCleanup(self.driver.quit)
        self.wait = WebDriverWait(self.driver, 8)
        bots = Path(__file__).resolve().parents[1]
        payload = (bots / "web_bot_adapter/shared_chromedriver_payload.js").read_text() + "\n" + (bots / "teams_bot_adapter/teams_chromedriver_payload.js").read_text()
        self.driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument",
            {"source": "window.initialData = {sendPerParticipantAudio: true, websocketPort: 9}; window.teamsInitialData = {perParticipantAudioUtteranceDelayMs: 0};\n" + payload},
        )
        with tempfile.NamedTemporaryFile(suffix=".html") as page:
            self.driver.get(Path(page.name).as_uri())

    def test_participant_audio_follows_the_incoming_stream_across_decoder_switches(self):
        driver = self.driver
        driver.execute_script("""
            const context = new AudioContext({sampleRate: 48000});
            function tone(volume) {
                const oscillator = context.createOscillator(), gain = context.createGain();
                const out = context.createMediaStreamDestination();
                gain.gain.value = volume;
                oscillator.connect(gain).connect(out);
                oscillator.start();
                return out.stream;
            }
            const nativeStream = tone(0.1), decodedStream = tone(0.6);
            window.peaks = [];
            let rendered = nativeStream, notify = () => {};
            const client = {
                getMediaStream: async () => rendered,
                changed: callback => { notify = callback; },
                dispose() { this.isDisposed = true; }
            };
            window.switchDecoder = enabled => { rendered = enabled ? decodedStream : nativeStream; notify(); };
            window.callManager.activeCall = {mediaSession: {getIncomingRawAudioStream: () => client}};
            ws.sendPerParticipantAudio = (id, pcm) => {
                if (id === 'test-speaker') window.peaks.push(pcm.reduce((max, v) => Math.max(max, Math.abs(v)), 0));
            };
            dominantSpeakerManager.upsertSpeechInterval('test-speech', Date.now()-1000, Date.now()+60000, 'test-speaker');
            const track = nativeStream.getAudioTracks()[0];
            handleAudioTrack({streams:[{id:'mainAudio-test'}], track, receiver:{track, getContributingSources: () => []}});
            context.resume();
        """)
        wait = self.wait
        wait.until(lambda d: d.execute_script("return peaks.filter(v => v > 0.05 && v < 0.2).length > 8"))
        driver.execute_script("switchDecoder(true)")
        wait.until(lambda d: d.execute_script("return peaks.filter(v => v > 0.3).length > 8"))
        driver.execute_script("peaks.length = 0")
        wait.until(lambda d: d.execute_script("return peaks.length > 12"))
        self.assertTrue(driver.execute_script("return peaks.every(v => v > 0.3)"), "The native track must not also produce clips while the decoder is selected")
        driver.execute_script("switchDecoder(false); peaks.length = 0")
        wait.until(lambda d: d.execute_script("return peaks.filter(v => v > 0.05 && v < 0.2).length > 8"))

        # Switch back while the last decoded frames are waiting for attribution.
        driver.execute_script("""
            window.teamsInitialData.perParticipantAudioUtteranceDelayMs = 1200;
            peaks.length = 0;
            window.returnedBeforeDecodedFrames = false;
            const previous = ws.sendJson.bind(ws);
            ws.sendJson = msg => {
                if (msg.type === 'WebRTCTrackIsNonSilent') setTimeout(() => {
                    window.returnedBeforeDecodedFrames = !peaks.some(v => v > 0.3);
                    switchDecoder(false);
                }, 80);
                previous(msg);
            };
            switchDecoder(true);
        """)
        wait.until(lambda d: d.execute_script("return returnedBeforeDecodedFrames && peaks.some(v => v > 0.3)"))

    def test_admission_captures_the_current_decoder_and_attributes_its_speakers(self):
        driver = self.driver
        driver.execute_script("""
            // The lobby has no playback stream yet when the meeting admits the bot.
            const lobby = {
                getMediaStream: () => new Promise(resolve => { window.finishLobbyRead = resolve; }),
                changed() {},
                dispose() { this.isDisposed = true; }
            };
            window.callManager.activeCall = {mediaSession: {getIncomingRawAudioStream: () => lobby}};
        """)
        self.wait.until(lambda d: d.execute_script("return typeof finishLobbyRead === 'function'"))
        driver.execute_script("""
            const audio = new AudioContext();
            const out = audio.createMediaStreamDestination();
            const oscillator = audio.createOscillator();
            oscillator.connect(out);
            oscillator.start();
            audio.resume();
            const decoder = {stream: out.stream, contributingSources: [11]};
            const client = {
                getMediaStream: () => out.stream,
                changed() {},
                dispose() { this.isDisposed = true; }
            };
            const participants = [11, 22].map(source => ({
                id: 'speaker-' + source, state: 'connected', hasAudioSource: id => id === source
            }));
            window.callManager.activeCall = {
                participants,
                mediaSession: {
                    mediaSession: {getCurrentSession: () => ({audioCodecManager: {decoder}})},
                    getIncomingRawAudioStream: () => client
                }
            };
            window.speakerIds = [];
            ws.sendPerParticipantAudio = (id, pcm) => {
                if (pcm.some(value => Math.abs(value) > 0.1)) speakerIds.push(id);
            };
            window.changeSpeaker = () => { decoder.contributingSources = [22]; };
            window.receiverManager.startPollingReceivers();
        """)
        self.wait.until(lambda d: d.execute_script("return speakerIds.includes('speaker-11')"))
        driver.execute_script("finishLobbyRead(null); changeSpeaker();")
        self.wait.until(lambda d: d.execute_script("return speakerIds.includes('speaker-22')"))
        driver.execute_script("speakerIds.length = 0")
        self.wait.until(lambda d: d.execute_script("return speakerIds.length >= 10"))
        self.assertEqual(set(driver.execute_script("return speakerIds")), {"speaker-22"})
