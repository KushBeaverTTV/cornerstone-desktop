# Third-party components and their licences

This repository contains only the Cornerstone code and one image. Everything
below is either a Python package you install yourself or a model file that
`jarvis` downloads itself. None of these files is stored in this repository.

| Component | How it is used | Licence (as published) | Notes |
|---|---|---|---|
| [Omarchy](https://github.com/omacom/omarchy) | The desktop these tools run on. | MIT (Copyright David Heinemeier Hansson) | Not a dependency. This repository does not include Omarchy code. |
| [openWakeWord](https://github.com/dscripka/openWakeWord) (Python package) | Wake-word listening in `jarvis/jarvisd.py` | Apache-2.0 for the code | Confirm against the upstream release before redistributing. |
| `hey_jarvis` wake-word model (from openWakeWord) | Downloaded by openWakeWord, used for "Hey Jarvis" | **CC BY-NC-SA 4.0 (non-commercial)**, per the model repository | Not included here. Using it is fine for personal use; it does not allow commercial use. |
| [Piper](https://github.com/rhasspy/piper) (`piper-tts` package) | Spoken replies in Jarvis | Check the package you install: the licence has changed between releases | Not included here. |
| `en_GB-alan-medium` Piper voice | Default spoken voice for Jarvis | Repository tagged MIT; the voice's own licence is not confirmed | Not included here. Confirm before redistributing. |
| [kokoro-onnx](https://github.com/thewh1teagle/kokoro-onnx) (Python package) | Alternative speech engine in Jarvis | MIT | Not included here. |
| Kokoro v1.0 model and voices (`kokoro-v1.0.onnx`, `voices-v1.0.bin`) | Used by kokoro-onnx | Apache-2.0 per the published mirrors; voice training data has its own attribution terms | Not included here. |
| [numpy](https://numpy.org/), [onnxruntime](https://onnxruntime.ai/) | Python dependencies of Jarvis | BSD-3-Clause and MIT | Not included here. |
| Mistral API | Optional cloud speech and text polish in dictation | Service terms of Mistral AI | Needs your own API key. Not included here. |
| `assets/banner.png` | Repository banner | Made for this project by the author | Not a third-party image. |

The Chrome extension in `muse-agent/usage-extension` is original code. It only
runs on the muse.ai and agent.meta.ai pages, makes no network requests of its
own, and passes the numbers to the native helper on your PC.
