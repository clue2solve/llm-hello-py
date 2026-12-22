# speech-hello-py

A small test app for speech through the Daari LLM Gateway. Open it in a browser to:

- see whether the app is connected to its gateway, and which models and voices it offers;
- send one short chat call;
- type text and hear it;
- record or upload audio and read the transcript;
- read, in plain words, why the gateway refused when it does.

## How it gets the gateway address and token

Only from the service binding. `c2a llm bind` puts one JSON document in the app's environment,
`C2A_SYSTEM_ENV`, and the app reads `OPENAI_BASE_URL` and `OPENAI_API_KEY` from the bound instance in it.
There is nothing to set by hand, and hand-set values are ignored.

The app starts without a binding and says so on its page. That matters: the platform only binds an app
that is up, so an app that exits when it is unbound can't be bound.

## Run it

```bash
c2a project use <project>
c2a llm create speech-hello                      # prints the binding's name
c2a app create speech-hello -g <this repo> -b <branch>
c2a app show speech-hello                        # wait for Status: Ready
c2a llm bind speech-hello <binding name>
curl "$(c2a app show speech-hello -f url)/llm-check"
```

## Speech

Speech is off for a new gateway instance. A project admin turns it on, picks the allowed models and sets
the monthly cap. The app then offers whatever the gateway offers, with no code change: when a second
provider is added, its models and voices show up in the pickers.

Speech calls cost money, so the app makes them only with an access code. Create a Daari Secret with one
key, `ACCESS_CODE`, and bind it with `c2a daari secrets bind speech-hello <k8sName>`.

`POST /speech-check` with the header `X-Access-Code` speaks a phrase, transcribes it back and returns
`{"ok", "roundtrip_match", "tts": {...}, "stt": {...}}`.
