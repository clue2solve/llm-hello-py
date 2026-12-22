import { useRef, useState } from "react";
import { toWav } from "./wav.js";

export const MAX_SECONDS = 120;
const BARS = 32;
const TICK_MS = 80;
const QUIET = Array(BARS).fill(0);

const WHY = {
  NotAllowedError: "The browser didn't allow the microphone. Allow it for this site, then try again.",
  NotFoundError: "No microphone was found. Connect one, or choose an audio file.",
  NotReadableError: "Another program is using the microphone. Close it, then try again.",
};

export const canRecord = () => Boolean(navigator.mediaDevices?.getUserMedia && window.MediaRecorder);

/** state is "idle", "asking", "recording" or "preparing"; clip is { url, wav, seconds, peak }. */
export function useRecorder() {
  const [state, setState] = useState("idle");
  const [seconds, setSeconds] = useState(0);
  const [levels, setLevels] = useState(QUIET);
  const [clip, setClip] = useState(null);
  const [error, setError] = useState("");
  const recorder = useRef(null);
  const url = useRef("");

  async function keep(blob) {
    setState("preparing");
    setError("");
    try {
      const made = await toWav(blob);
      if (url.current) URL.revokeObjectURL(url.current);
      url.current = URL.createObjectURL(made.wav);
      setClip({ ...made, url: url.current });
    } catch {
      setError("This browser can't read that audio. Try recording again, or a WAV or MP3 file.");
    }
    setState("idle");
  }

  async function start() {
    setState("asking");
    setError("");
    // Made during the click, because Safari keeps one made later silent.
    const context = new AudioContext();
    context.resume();
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const made = new MediaRecorder(stream);
      const analyser = context.createAnalyser();
      analyser.fftSize = 1024;
      context.createMediaStreamSource(stream).connect(analyser);
      const wave = new Uint8Array(analyser.fftSize);
      const chunks = [];
      const began = performance.now();
      const timer = setInterval(() => {
        const passed = (performance.now() - began) / 1000;
        analyser.getByteTimeDomainData(wave);
        let top = 0;
        for (const v of wave) top = Math.max(top, Math.abs(v - 128) / 128);
        setLevels((old) => [...old.slice(1), top]);
        setSeconds(Math.min(passed, MAX_SECONDS));
        if (passed >= MAX_SECONDS && made.state === "recording") made.stop();
      }, TICK_MS);
      made.ondataavailable = (e) => chunks.push(e.data);
      made.onstop = () => {
        clearInterval(timer);
        stream.getTracks().forEach((t) => t.stop());
        context.close();
        recorder.current = null;
        keep(new Blob(chunks, { type: made.mimeType }));
      };
      made.start();
      recorder.current = made;
      setSeconds(0);
      setLevels(QUIET);
      setState("recording");
    } catch (e) {
      stream?.getTracks().forEach((t) => t.stop());
      context.close();
      setError(WHY[e.name] || "Recording didn't start. Try again, or choose an audio file.");
      setState("idle");
    }
  }

  const stop = () => recorder.current?.state === "recording" && recorder.current.stop();
  return { state, seconds, levels, clip, error, start, stop, keep };
}
