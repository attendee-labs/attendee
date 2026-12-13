(() => {
    if (window.__reduxStoreSnifferInstalled) return;
    window.__reduxStoreSnifferInstalled = true;
  
    const STORE_PROP = "__reduxStore";
    const EVENT_NAME = "__reduxStoreFound";
  
    function isReduxStore(x) {
      if (
        !x ||
        typeof x.getState !== "function" ||
        typeof x.dispatch !== "function" ||
        typeof x.subscribe !== "function"
      ) {
        return false;
      }
      try {
        const state = x.getState();
        return state && "meeting" in state;
      } catch (_) {
        return false;
      }
    }
  
    function exposeStore(store) {
      if (window[STORE_PROP] === store) return;
      try {
        Object.defineProperty(window, STORE_PROP, {
          value: store,
          configurable: true,
          enumerable: false,
          writable: false,
        });
      } catch (_) {
        window[STORE_PROP] = store;
      }
  
      // Optional: keep a snapshot updated (can be heavy if state is huge)
      // window.__reduxState = store.getState();
      // store.subscribe(() => { window.__reduxState = store.getState(); });
  
      window.dispatchEvent(new Event(EVENT_NAME));
    }
  
    function getReactInternalFromNode(node) {
      if (!node) return null;
  
      // React 16/17 root container
      if (node._reactRootContainer && node._reactRootContainer._internalRoot) {
        return node._reactRootContainer._internalRoot;
      }
  
      // React attaches internals on DOM nodes with these keys
      const keys = Object.keys(node);
      for (let i = 0; i < keys.length; i++) {
        const k = keys[i];
        if (k.startsWith("__reactContainer$") || k.startsWith("__reactFiber$")) {
          return node[k];
        }
      }
      return null;
    }
  
    function normalizeToFiber(nodeOrRoot) {
      if (!nodeOrRoot) return null;
  
      // FiberRoot has .current
      if (nodeOrRoot.current && nodeOrRoot.current.memoizedProps !== undefined) {
        return nodeOrRoot.current;
      }
  
      // FiberNode typically has .memoizedProps / .return / .child
      if (nodeOrRoot.memoizedProps !== undefined || nodeOrRoot.child || nodeOrRoot.return) {
        return nodeOrRoot;
      }
  
      return null;
    }
  
    function rootFromFiber(fiber) {
      let n = fiber;
      const seen = new Set();
      while (n && n.return && !seen.has(n.return)) {
        seen.add(n);
        n = n.return;
      }
      return n || fiber;
    }
  
    function findStoreStartingAtFiber(fiber) {
      const start = rootFromFiber(fiber);
      const stack = [start];
      const seen = new Set();
      let steps = 0;
      const MAX_STEPS = 100000;
  
      while (stack.length && steps < MAX_STEPS) {
        const f = stack.pop();
        steps++;
        if (!f || seen.has(f)) continue;
        seen.add(f);
  
        const mp = f.memoizedProps;
        if (mp && isReduxStore(mp.store)) return mp.store;
  
        const pp = f.pendingProps;
        if (pp && isReduxStore(pp.store)) return pp.store;
  
        // DFS
        if (f.sibling) stack.push(f.sibling);
        if (f.child) stack.push(f.child);
      }
      return null;
    }
  
    function candidateRootElements() {
      const sels = ["#root", "#app", "#__next", "#gatsby-focus-wrapper", "[data-reactroot]"];
      const out = [];
      for (const s of sels) {
        const el = document.querySelector(s);
        if (el) out.push(el);
      }
      if (document.body) out.push(document.body);
      return out;
    }
  
    function scanForStoreOnce() {
      if (window[STORE_PROP] && isReduxStore(window[STORE_PROP])) return true;
  
      // 1) Try common roots first
      const roots = candidateRootElements();
      for (const el of roots) {
        const internal = getReactInternalFromNode(el);
        const fiber = normalizeToFiber(internal);
        if (fiber) {
          const store = findStoreStartingAtFiber(fiber);
          if (store) {
            exposeStore(store);
            return true;
          }
        }
      }
  
      // 2) Limited DOM scan fallback (avoid heavy full-page scans)
      const walker = document.createTreeWalker(
        document.documentElement || document,
        NodeFilter.SHOW_ELEMENT
      );
      let count = 0;
      const MAX_NODES = 2000;
  
      while (walker.nextNode() && count < MAX_NODES) {
        count++;
        const el = walker.currentNode;
        const internal = getReactInternalFromNode(el);
        const fiber = normalizeToFiber(internal);
        if (!fiber) continue;
  
        const store = findStoreStartingAtFiber(fiber);
        if (store) {
          exposeStore(store);
          return true;
        }
      }
  
      return false;
    }
  
    function startWatching() {
      // Try immediately (in case of very fast mount/hydration)
      if (scanForStoreOnce()) return;
  
      // Watch DOM mutations to retry cheaply as app mounts
      const mo = new MutationObserver(() => {
        if (scanForStoreOnce()) mo.disconnect();
      });
  
      const target = document.documentElement || document;
      try {
        mo.observe(target, { childList: true, subtree: true });
      } catch (_) {}
  
      // Poll indefinitely at 1s intervals until the store is found
      const timer = setInterval(() => {
        if (scanForStoreOnce()) {
          clearInterval(timer);
          try { mo.disconnect(); } catch (_) {}
        }
      }, 1000);
    }
  
    // Promise helper for Selenium
    window.__waitForReduxStore = function __waitForReduxStore(timeoutMs = 10000) {
      if (window[STORE_PROP] && isReduxStore(window[STORE_PROP])) {
        return Promise.resolve(window[STORE_PROP]);
      }
      return new Promise((resolve, reject) => {
        const t = setTimeout(() => {
          window.removeEventListener(EVENT_NAME, onFound);
          reject(new Error("Timed out waiting for Redux store"));
        }, timeoutMs);
  
        function onFound() {
          if (window[STORE_PROP] && isReduxStore(window[STORE_PROP])) {
            clearTimeout(t);
            window.removeEventListener(EVENT_NAME, onFound);
            resolve(window[STORE_PROP]);
          }
        }
  
        window.addEventListener(EVENT_NAME, onFound);
        // Kick an extra scan right away
        scanForStoreOnce();
      });
    };
  
    setTimeout(startWatching, 1000);
  })();

class LiveTranscriptListWatcher {
    constructor() {
      this.currentMessageMap = new Map(); // msgId -> message data
    }

    processLiveTranscriptChange(newLTMessage) {
      if (!newLTMessage || typeof newLTMessage !== 'object') return;

      const collectCaptions = !!window.initialData?.collectCaptions;
      if (!collectCaptions && !window.initialData?.sendCaptionActivity) return;

      const next = new Map(Object.entries(newLTMessage));
      const prev = this.currentMessageMap;

      for (const [msgId, message] of next) {
        const old = prev.get(msgId);

        // Only forward to finalization manager if new or changed
        if (!old || old.text !== message.text || old.done !== message.done) {
          if (message.user?.userId != null) {
            window.captionActivityReporter?.captionReceived(message.user.userId.toString());
          }

          if (collectCaptions && message.user?.userId != null) {
            // It's defined in zoom_web_chromedriver_page.js. Ugly.
            transcriptMessageFinalizationManager.addMessage({
              userId: message.user.userId,
              msgId: message.msgId,
              text: message.text,
              done: message.done,
            });
          }
        }
      }

      this.currentMessageMap = next;
    }
}

const liveTranscriptListWatcher = new LiveTranscriptListWatcher();
window.liveTranscriptListWatcher = liveTranscriptListWatcher;

// The SDK puts each meeting chat message in newChat.meetingChat, but on some accounts it never
// fires onReceiveChatMsg for it, so the bot records no chat at all. This reads the messages from
// the store, as LiveTranscriptListWatcher does for captions, as a fallback. A message's msgId is
// the content.messageId onReceiveChatMsg carries, and both paths record the ids they send.
// The SDK writes a new message to the store just before it fires onReceiveChatMsg, so the store
// waits SEND_DELAY_MS and sends the message only if the callback hasn't. Edits don't fire
// onReceiveChatMsg, so the store sends them right away.
class MeetingChatListWatcher {
    // Messages sent more than this before the bot loaded are chat history (continuous meeting
    // chat), which onReceiveChatMsg doesn't report either.
    static HISTORY_GRACE_MS = 60 * 1000;
    static SEND_DELAY_MS = 200;

    constructor() {
      this.startedAtMs = Date.now();
      // msgId -> { text: the store's text, to spot edits; sentAtMs: item.t when first seen }.
      // The SDK moves item.t to the edit time when a message is edited, so the first one is kept.
      this.storeStateByMsgId = new Map();
      this.sentMsgIds = new Set(); // ids sent by either path
      this.lastList = null;
      this.lastLength = -1;
      this.reportedMissingText = false;
      this.sentFromStoreCount = 0;
    }

    // Called by onReceiveChatMsg. Records that the message with this id is being sent. False when
    // the store already sent it.
    markSentByCallback(msgId) {
      if (this.sentMsgIds.has(msgId)) return false;
      this.sentMsgIds.add(msgId);
      return true;
    }

    processMeetingChatChange(meetingChat) {
      if (!Array.isArray(meetingChat)) return;
      // Most store updates are not chat: skip them unless the list changed.
      if (meetingChat === this.lastList && meetingChat.length === this.lastLength) return;
      this.lastList = meetingChat;
      this.lastLength = meetingChat.length;

      for (const item of meetingChat) {
        try {
          this.processItem(item);
        } catch (error) {
          window.ws?.sendJson({ type: 'ChatMessageError', error: error.message });
        }
      }
    }

    processItem(item) {
      if (!item || !item.msgId) return;
      // The bot's own messages are recorded too: onReceiveChatMsg doesn't report them, so they come from here.
      // Only those to everyone (receiverId 0), since a chat message's `to` can't name any other recipient.
      if (item.isMyMessage && String(item.receiverId) !== '0') return;

      const text = typeof item.content?.text === 'string' ? item.content.text : null;
      if (text === null) {
        // A file, or a shape this code does not know; say so once.
        if (!item.isFile && !this.reportedMissingText) {
          this.reportedMissingText = true;
          window.ws?.sendJson({ type: 'ChatMessageError', error: 'meetingChat item has no content.text; keys: ' + Object.keys(item.content || {}).join(',') });
        }
        return;
      }

      const state = this.storeStateByMsgId.get(item.msgId);
      if (state) {
        if (state.text === text) return;
        // An edit.
        state.text = text;
        this.sendFromStore(item, state.sentAtMs);
        return;
      }

      const sentAtMs = parseInt(item.t, 10);
      this.storeStateByMsgId.set(item.msgId, { text, sentAtMs });
      if (sentAtMs < this.startedAtMs - MeetingChatListWatcher.HISTORY_GRACE_MS) return;

      setTimeout(() => {
        // onReceiveChatMsg sent it, or an edit made during the delay did.
        if (this.sentMsgIds.has(item.msgId)) return;
        try {
          this.sendFromStore(item, sentAtMs);
        } catch (error) {
          window.ws?.sendJson({ type: 'ChatMessageError', error: error.message });
        }
      }, MeetingChatListWatcher.SEND_DELAY_MS);
    }

    sendFromStore(item, sentAtMs) {
      this.sentMsgIds.add(item.msgId);

      this.sentFromStoreCount++;
      if (this.sentFromStoreCount % 50 === 1) {
        window.ws?.sendJson({ type: 'ChatMessageSentFromStore', count: this.sentFromStoreCount, isEdited: !!item.isEdited });
      }

      // isChatMessageToBot and getChatMessageThreadInfo are defined in zoom_web_chromedriver_page.js.
      window.ws?.sendJson({
        type: 'ChatMessage',
        message_uuid: item.msgId,
        participant_uuid: String(item.senderId),
        timestamp: Math.floor((Number.isNaN(sentAtMs) ? Date.now() : sentAtMs) / 1000),
        text: item.content.text,
        to_bot: isChatMessageToBot(item),
        additional_data: getChatMessageThreadInfo(item.msgId),
      });
    }
}

const meetingChatListWatcher = new MeetingChatListWatcher();
window.meetingChatListWatcher = meetingChatListWatcher;

// Detects when someone else in the meeting (the host or a co-host, alone or with Mute All) mutes
// the bot. When the server mutes a participant, it clears the lowest bit of their caps and sets it
// again about 100 ms later; the Zoom client shows "The host muted you" when the bit comes back on
// while the participant is muted. Muting itself only changes meeting.currentUser.muted. The bit is
// also off while the bot joins and comes on when it joins the audio muted, so it only counts when
// the bit went from on to off while the bot was in the audio. While muted by someone else, the bot
// doesn't unmute itself (turnOnMic in zoom_web_chromedriver_payload.js checks mutedByOtherParticipant).
// A false positive would keep the bot from talking, so this only runs when the bot mutes itself
// between voice agent turns (ENABLE_VOICE_AGENT_AUTOMUTE).
class BotMicrophoneWatcher {
    static MUTED_BY_OTHER_PARTICIPANT_CAPS_BIT = 1;
    static UNMUTE_DIALOG_BUTTON_ATTEMPTS = 20;
    static UNMUTE_DIALOG_BUTTON_RETRY_MS = 100;

    constructor() {
      this.lastCurrentUser = null;
      // Whether the caps bit was set in the last state seen, or null before the first one
      this.capsBitSet = null;
      // Whether the caps bit went from on to off while the bot was in the audio
      this.capsBitClearedInAudio = false;
      this.mutedByOtherParticipant = false;
      this.unmuteByHostDialogVisible = false;
    }

    processCurrentUserChange(currentUser, isHost) {
      if (!window.initialData?.muteBotBetweenVoiceAgentTurns) return;
      if (!currentUser || currentUser === this.lastCurrentUser) return;
      this.lastCurrentUser = currentUser;

      const capsBitWasSet = this.capsBitSet;
      const caps = currentUser.caps;
      this.capsBitSet = typeof caps === 'number' ? (caps & BotMicrophoneWatcher.MUTED_BY_OTHER_PARTICIPANT_CAPS_BIT) !== 0 : null;

      if (capsBitWasSet === true && this.capsBitSet === false) {
        this.capsBitClearedInAudio = !!currentUser.audio;
      }

      if (capsBitWasSet === false && this.capsBitSet === true) {
        const capsBitWasClearedInAudio = this.capsBitClearedInAudio;
        this.capsBitClearedInAudio = false;
        // Like the Zoom client, only count it when the bot is in the audio and isn't the host
        if (capsBitWasClearedInAudio && currentUser.muted === true && currentUser.audio && !isHost && !this.mutedByOtherParticipant) {
          this.mutedByOtherParticipant = true;
          window.ws?.sendJson({
            type: 'BotMediaDeviceStateChangedByOtherParticipant',
            // The store doesn't say who muted the bot
            other_participant_id: null,
            change_type: 'mute_microphone'
          });
          return;
        }
      }

      // The bot doesn't unmute itself while muted by someone else, so this unmute wasn't the bot's
      if (currentUser.muted === false && this.mutedByOtherParticipant) {
        this.mutedByOtherParticipant = false;
        window.ws?.sendJson({ type: 'BotMicrophoneUnmutedByOtherParticipant' });
      }
    }

    // The host's "Ask to Unmute" opens a dialog that waits for the participant to accept, and no
    // one is there to accept it for the bot, so the bot accepts it itself. That unmutes the bot,
    // even when participants can't unmute themselves, and processCurrentUserChange then clears
    // mutedByOtherParticipant, so the bot's next audio is heard.
    processUnmuteByHostDialogChange(unmuteByHost) {
      const visible = !!unmuteByHost?.visible;
      const wasVisible = this.unmuteByHostDialogVisible;
      this.unmuteByHostDialogVisible = visible;
      if (!visible || wasVisible) return;

      // Click outside the store update that opened the dialog, once the dialog has rendered
      setTimeout(() => this.acceptUnmuteRequest(0), 0);
    }

    acceptUnmuteRequest(attempt) {
      if (!this.unmuteByHostDialogVisible) return;

      const dialog = document.querySelector('.dialog-unmute-container');
      const unmuteButton = dialog && Array.from(dialog.querySelectorAll('button')).find(button => button.innerText.trim() === 'Unmute');
      if (unmuteButton) {
        // Clicking unmutes the bot right away, which clears mutedByOtherParticipant
        const mutedByOtherParticipant = this.mutedByOtherParticipant;
        unmuteButton.click();
        window.ws?.sendJson({ type: 'BotAcceptedUnmuteRequest', mutedByOtherParticipant });
        return;
      }

      if (attempt + 1 < BotMicrophoneWatcher.UNMUTE_DIALOG_BUTTON_ATTEMPTS) {
        setTimeout(() => this.acceptUnmuteRequest(attempt + 1), BotMicrophoneWatcher.UNMUTE_DIALOG_BUTTON_RETRY_MS);
        return;
      }
      window.ws?.sendJson({ type: 'Error', message: 'Unmute button not found in the unmute request dialog' });
    }
}

const botMicrophoneWatcher = new BotMicrophoneWatcher();
window.botMicrophoneWatcher = botMicrophoneWatcher;

function onReduxStoreFound() {
    const store = window.__reduxStore;
    if (!store) return;

    try {
      window.ws?.sendJson({
        type: 'ReduxStoreFound',
      });
    } catch (e) {
      console.log('Failed to send ReduxStoreFound event', e);
    }

    store.subscribe(() => {
      const next = store.getState();
      window.liveTranscriptListWatcher.processLiveTranscriptChange(next.newLiveTranscription?.newLTMessage || {});
      window.meetingChatListWatcher.processMeetingChatChange(next.newChat?.meetingChat);
      window.botMicrophoneWatcher.processCurrentUserChange(next.meeting?.currentUser, next.meeting?.isHost);
      window.botMicrophoneWatcher.processUnmuteByHostDialogChange(next.dialog?.unmuteByHost);
    });
  }
  
  if (window.__reduxStore) {
    onReduxStoreFound();
  } else {
    window.addEventListener("__reduxStoreFound", onReduxStoreFound, { once: true });
  }