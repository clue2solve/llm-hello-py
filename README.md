# speech-hello-py

A small test app for speech through the Daari LLM Gateway. Open it in a browser to:

- see whether the app is connected to its gateway, and which models and voices it offers;
- send one short chat call;
- record up to two minutes (or choose a file), play it back, and turn it into text;
- type text and hear it;
- read, in plain words, why the gateway refused when it does.

## How it gets the gateway address and token

Only from the service binding. `c2a llm bind` puts one JSON document in the app's environment,
`C2A_SYSTEM_ENV`, and the app reads `OPENAI_BASE_URL` and `OPENAI_API_KEY` from the bound instance in it.
There is nothing to set by hand, and hand-set values are ignored.

The app starts without a binding. That matters: the platform only binds an app that is up, so an app that
exits when it is unbound can't be bound.

## Password

Every route but `/healthz` needs one password, speech included. It is a Daari Secret with one key,
`ACCESS_CODE` (at least 12 characters), bound to the app. While none is bound, the app is up but closed, and
says so. It never opens without one.

- **Browser:** it asks once, then remembers until you close it. Any user name works.
- **curl:** `curl -u me "$URL/llm-check"` asks for the password without showing it. Don't write the password
  after `me:` on the command line, where the shell's history keeps it.

A wrong password takes a second to answer. After 10 wrong ones from one address within 10 minutes, that address
waits out the 10 minutes; nobody else does. Behind a load balancer that hides callers' addresses only the
one-second delay applies, so pick a long password.

After you change the password, bind the Secret again: the app reads it from the binding.

## Run it

```bash
c2a project use <project>
c2a llm create speech-hello                      # prints the binding's name
c2a app create speech-hello -g <this repo> -b <branch>
c2a app show speech-hello                        # wait for Status: Ready
c2a llm bind speech-hello <binding name>
c2a daari secrets bind speech-hello <the password Secret's k8sName>
curl -u me "$(c2a app show speech-hello -f url)/llm-check"
```

`c2a daari secrets create` takes values only on the command line, where the shell's history and other programs
can see them. To keep the password off it, create the Secret in the console or through the CLI's Python SDK.

## The page

A small React app. Its source is in `web/`, and the built files in `static/` are committed, so the platform
builds only Python: a `package.json` at the root would make it build a Node app instead. After a change:

```bash
cd web && npm ci && npm run build
```

The page talks only to this server. The gateway token stays on the server, and the browser itself handles the
password.

Recording works in the browser even while speech is off. Chrome records WebM and Safari records MP4; the page
turns either into 16 kHz mono WAV before it is played back or sent, because the gateway passes audio on as it gets
it and not every speech provider takes the other two. The microphone needs https (or localhost).

## Speech

Speech is off for a new gateway instance. A project admin turns it on, picks the allowed models and sets
the monthly cap. The app then offers whatever the gateway offers, with no code change: when a second
provider is added, its models and voices show up in the pickers.

`curl -u me -X POST "$URL/speech-check"` speaks a phrase, transcribes it back and returns
`{"ok", "roundtrip_match", "tts": {...}, "stt": {...}}`. It is a paid call.
