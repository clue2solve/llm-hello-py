// Every call goes to this app's own server, which holds the gateway token. The browser
// adds the page password by itself; nothing here ever sees either one.
export async function call(path, init) {
  let r;
  try {
    r = await fetch(path, init);
  } catch {
    throw new Error("This app didn't answer. Check your connection and try again.");
  }
  if (r.ok) return r;
  let body = {};
  try {
    body = await r.json();
  } catch {
    // not JSON: the general message below is used
  }
  throw new Error(body.message || "That didn't work. Try again.");
}

export const getStatus = async () => (await call("api/status")).json();
export const checkChat = async () => (await call("llm-check")).json();

export async function speak(text, model, voice) {
  const r = await call("api/speak", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text, model, voice }),
  });
  const get = (k) => r.headers.get(`x-c2a-${k}`);
  return { audio: await r.blob(), provider: get("provider"), model: get("model"), "cost-usd": get("cost-usd") };
}

export async function transcribe(wav, model) {
  const form = new FormData();
  form.append("file", wav, "clip.wav");
  form.append("model", model);
  return (await call("api/transcribe", { method: "POST", body: form })).json();
}
