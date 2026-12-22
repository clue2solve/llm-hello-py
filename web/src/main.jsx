import { useCallback, useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { checkChat, getStatus, speak, transcribe } from "./api.js";
import "./app.css";
import { MAX_SECONDS, canRecord, useRecorder } from "./useRecorder.js";

const clock = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
const used = (r) => `${r.provider}, ${r.model}. Estimated cost $${r["cost-usd"]}.`;

function modelLabel(m) {
  if (m.alias) return m.default ? `${m.id} (default)` : m.id;
  return m.price ? `${m.id} ($${m.price.usd} per ${m.price.unit.replace("_", " ")})` : m.id;
}

/** A model choice that follows the gateway's list until the person picks one. */
function useModel(models, fallback) {
  const [picked, setPicked] = useState("");
  const known = models.some((m) => m.id === picked);
  return [known ? picked : (models.find((m) => m.default) || models[0])?.id || fallback, setPicked];
}

function ModelPicker({ id, models, value, onChange }) {
  if (!models.length) return null;
  return (
    <div>
      <label htmlFor={id}>Model</label>
      <select id={id} value={value} onChange={(e) => onChange(e.target.value)}>
        {models.map((m) => <option key={m.id} value={m.id}>{modelLabel(m)}</option>)}
      </select>
    </div>
  );
}

/** Why a speech call can't be made right now, and a way to look again without losing a recording. */
function SpeechOff({ what, why, onRetry }) {
  return (
    <div className="off">
      <p><strong>{what}</strong> {why}</p>
      <button type="button" className="link" onClick={onRetry}>Check again</button>
    </div>
  );
}

function Recorder({ models, off, onRetry }) {
  const rec = useRecorder();
  const [model, setModel] = useModel(models, "stt-auto");
  const [result, setResult] = useState(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const recording = rec.state === "recording";
  const waiting = rec.state === "asking" || rec.state === "preparing";
  const { clip } = rec;

  const clear = () => { setResult(null); setError(""); };
  async function send() {
    setBusy(true);
    clear();
    try {
      setResult(await transcribe(clip.wav, model));
    } catch (e) {
      setError(e.message);
    }
    setBusy(false);
  }

  const line = {
    idle: clip ? "Record again to replace this clip." : "Press the button and speak.",
    asking: "Allow the microphone if your browser asks.",
    recording: "Listening. The bars move when it hears you.",
    preparing: "Getting your clip ready…",
  }[rec.state];

  return (
    <section aria-labelledby="h-rec">
      <h2 id="h-rec">Speech to text</h2>
      <div className={`stage ${recording ? "on" : ""}`}>
        <button id="record" type="button" className="record" disabled={waiting || busy || !canRecord()}
          onClick={() => { if (recording) rec.stop(); else { clear(); rec.start(); } }}>
          <span className="shape" aria-hidden="true" />
          <span className="sr">{recording ? "Stop recording" : "Start recording"}</span>
        </button>
        <div className="meter" aria-hidden="true">
          {rec.levels.map((v, i) => <i key={i} style={{ height: `${recording ? 6 + 94 * Math.min(1, v * 1.8) : 6}%` }} />)}
        </div>
        <span id="time" className="time">{clock(recording ? rec.seconds : 0)} <small>/ {clock(MAX_SECONDS)}</small></span>
      </div>
      <p id="rec-line" className="soft" role="status">
        {canRecord() ? line : "This browser can't record here. Choose an audio file instead."}
      </p>
      {rec.error && <p id="rec-error" className="bad" role="alert">{rec.error}</p>}

      {clip && !recording && (
        <div className="clip">
          <label htmlFor="playback">Your clip, {clip.seconds.toFixed(1)} seconds</label>
          <audio id="playback" key={clip.url} src={clip.url} controls />
          {clip.peak < 0.01 && <p className="warn">This clip is silent. Check which microphone your browser uses.</p>}
        </div>
      )}

      {off
        ? <SpeechOff what="You can record and play back now, but not send it yet." why={off} onRetry={onRetry} />
        : (
          <div className="row">
            <ModelPicker id="stt-model" models={models} value={model} onChange={setModel} />
            <button id="send" type="button" className="main" disabled={!clip || recording || waiting || busy} onClick={send}>
              {busy ? "Turning it into text…" : "Turn it into text"}
            </button>
          </div>
        )}
      <div id="stt-out" role="status">
        {result && <><blockquote>{result.text || "No words were heard."}</blockquote><p className="soft">{used(result)}</p></>}
        {error && <p className="bad">{error}</p>}
      </div>

      <label htmlFor="file" className="gap">Or choose an audio file</label>
      <input id="file" type="file" accept="audio/*" disabled={recording || waiting || busy}
        onChange={(e) => { const f = e.target.files[0]; if (f) { clear(); rec.keep(f); } e.target.value = ""; }} />
    </section>
  );
}

function voicesFor(model, speech) {
  const pinned = model.includes(":") ? model.split(":")[0] : null;
  return [
    ...speech.portable_voices.filter((v) => !pinned || v.providers[pinned]).map((v) => [v.id, v.id]),
    ...speech.voices.filter((v) => !pinned || v.provider === pinned)
      .map((v) => [v.id, `${v.voice_id} (${[v.provider, v.gender, v.description].filter(Boolean).join(", ")})`]),
  ];
}

function Speaker({ speech, off, offTitle, onRetry }) {
  const [text, setText] = useState("Hello from Clue to App. The speech gateway is working.");
  const [model, setModel] = useModel(speech.tts, "tts-auto");
  const [picked, setPicked] = useState("narrator-en-f");
  const [result, setResult] = useState(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const voices = voicesFor(model, speech);
  const voice = voices.some(([id]) => id === picked) ? picked : voices[0]?.[0] || "narrator-en-f";

  async function go() {
    setBusy(true);
    setError("");
    try {
      const made = await speak(text, model, voice);
      if (result) URL.revokeObjectURL(result.url);
      setResult({ ...made, url: URL.createObjectURL(made.audio) });
    } catch (e) {
      setError(e.message);
    }
    setBusy(false);
  }

  return (
    <section aria-labelledby="h-tts">
      <h2 id="h-tts">Text to speech</h2>
      {off ? <SpeechOff what={offTitle} why={off} onRetry={onRetry} /> : (
        <>
          <label htmlFor="text">Text to say</label>
          <textarea id="text" maxLength={1000} value={text} onChange={(e) => setText(e.target.value)} />
          <div className="row">
            <ModelPicker id="tts-model" models={speech.tts} value={model} onChange={setModel} />
            <div>
              <label htmlFor="voice">Voice</label>
              <select id="voice" value={voice} onChange={(e) => setPicked(e.target.value)}>
                {voices.map(([id, label]) => <option key={id} value={id}>{label}</option>)}
              </select>
            </div>
          </div>
          <button id="speak" type="button" className="main" disabled={busy || !text.trim()} onClick={go}>
            {busy ? "Making the audio…" : "Say it"}
          </button>
          <div id="tts-out" role="status">
            {result && <><audio id="player" key={result.url} src={result.url} controls autoPlay /><p className="soft">{used(result)}</p></>}
            {error && <p className="bad">{error}</p>}
          </div>
        </>
      )}
    </section>
  );
}

function Connection({ status, problem }) {
  const [chat, setChat] = useState(null);
  const [busy, setBusy] = useState(false);
  async function ask() {
    setBusy(true);
    try {
      const b = await checkChat();
      const by = [b.provider, b.model].filter(Boolean).join(", ");
      setChat(b.ok ? { ok: true, text: `It answered "${b.reply}" (${by}).` } : { text: "The model sent an empty answer." });
    } catch (e) {
      setChat({ text: e.message });
    }
    setBusy(false);
  }
  const ok = status?.connected;
  return (
    <section aria-labelledby="h-conn">
      <h2 id="h-conn">Connection</h2>
      <p id="conn" role="status" className={ok ? "ok" : status || problem ? "bad" : ""}>
        {ok ? "Connected to the gateway." : problem || status?.message || "Checking…"}
      </p>
      {status?.bound && (
        <dl>
          <dt>Binding</dt><dd>{status.binding}</dd>
          <dt>Gateway</dt><dd>{status.gateway}</dd>
          {status.token_expires_at && <><dt>Token valid until</dt><dd>{new Date(status.token_expires_at * 1000).toLocaleString()}</dd></>}
          {status.chat_models.length > 0 && <><dt>Chat models</dt><dd>{status.chat_models.join(", ")}</dd></>}
        </dl>
      )}
      <button id="chat" type="button" className="gap" disabled={!ok || busy} onClick={ask}>
        {busy ? "Asking…" : "Send a short chat call"}
      </button>
      <p id="chat-out" role="status" className={chat?.ok ? "ok" : "bad"}>{chat?.text}</p>
    </section>
  );
}

const NO_SPEECH = { state: "off", tts: [], stt: [], voices: [], portable_voices: [] };

function App() {
  const [status, setStatus] = useState(null);
  const [problem, setProblem] = useState("");
  const latest = useRef(0);
  const load = useCallback(async () => {
    const turn = ++latest.current;
    try {
      const s = await getStatus();
      if (turn === latest.current) { setStatus(s); setProblem(""); }
    } catch (e) {
      if (turn === latest.current) setProblem(e.message);
    }
  }, []);
  useEffect(() => { load(); }, [load]);

  const speech = status?.speech || NO_SPEECH;
  const why = problem || (!status && "Checking the gateway…") || (speech.state !== "ready" && (speech.message || status.message)) || "";
  // The gateway can allow one direction and not the other; that isn't a fault.
  const only = (one) => `This app's gateway instance only allows ${one} for now.`;
  return (
    <main>
      <h1>Speech test</h1>
      <p className="soft">Record your voice, turn it into text, and hear text read aloud, through the Daari LLM Gateway.</p>
      <Recorder models={speech.stt} off={why || (!speech.stt.length && only("text to speech"))} onRetry={load} />
      <Speaker speech={speech} off={why || (!speech.tts.length && only("speech to text"))}
        offTitle="Text to speech isn't on yet." onRetry={load} />
      <Connection status={status} problem={problem} />
    </main>
  );
}

createRoot(document.getElementById("root")).render(<App />);
