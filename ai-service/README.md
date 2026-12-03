# CaptionAI Local Whisper Service

This local service transcribes PCM WAV chunks with `faster-whisper` and analyzes vocal emotion from audio. The English SER model remains `superb/wav2vec2-base-superb-er`; Hindi and Telugu use a separate, optional multilingual checkpoint trained by `train_ser.py`. The SER endpoint receives audio only; transcripts are not passed to either classifier. Hindi/Telugu emotion inference is reported as unavailable until a fine-tuned local checkpoint is installed. No Hindi/Telugu model or accuracy is fabricated. Audio is held in temporary files for decoding and removed after each request; it is not stored as a session recording. Transcripts and accepted emotion labels are saved to MongoDB.

The browser sends a six-second rolling audio window for emotion analysis. FastAPI uses Silero VAD to crop speech and rejects clips with less than one second of detected speech. Hindi/Telugu model scores are exponentially smoothed per session; the default smoothing and confidence thresholds are configurable and should be calibrated on a held-out dataset before deployment.

The requirements pin PyAV below version 19 because PyAV 19 removed the `metadata_errors` option that the current `faster-whisper` decoder still passes to `av.open()`.

## Setup (PowerShell)

From the repository root:

```powershell
cd ai-service
py -m venv .venv
.\.venv\Scripts\Activate.ps1
.\.venv\Scripts\python.exe -m pip install --extra-index-url https://download.pytorch.org/whl/cpu -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000
```

Use this project's `.venv` Python path even if another project's environment is active in the terminal; this keeps CaptionAI's dependencies separate.

For the first run, allow time for the Whisper and existing English/SpeechBrain SER model downloads. `WHISPER_MODEL` can be set to a supported `faster-whisper` model size such as `tiny`, `base`, or `small`; `base` is the default. `SER_MODEL` selects the existing English emotion model. `SER_MODEL_PATH` selects the local Hindi/Telugu checkpoint and defaults to `ai-service/models/hindi_telugu_ser`. Set `SER_ENABLED=false` to run transcription without loading emotion models. Hindi/Telugu emotion remains unavailable until that path contains a trained checkpoint.

`SER_CONFIDENCE_THRESHOLD` (Hindi/Telugu) defaults to `0.60`, `SER_MIN_MARGIN` defaults to `0.20`, and `SER_SAMPLE_RATE` defaults to `16000`. The sample rate must be `8000` or `16000` for Silero VAD and must match the checkpoint's feature extractor; live browser audio is resampled to it. These are initial configurable gates, not validated values; tune them using held-out Hindi and Telugu audio. `SER_SMOOTHING_ALPHA` defaults to `0.60` (higher values favor the newest audio window). Model scores below the confidence or margin gate are returned as uncertain instead of forcing an emotion label.

Then, in `backend/.env`, set:

```env
AI_SERVICE_MODE=whisper
AI_SERVICE_URL=http://localhost:8000
```

Restart the Node.js backend after changing its environment. Keep `AI_SERVICE_MODE=mock` to use mock captions without installing Python dependencies or downloading a model. Never put the MongoDB URI or credentials in this service's configuration.

## API

- `GET /health` reports ASR, English SER, Hindi/Telugu SER, and comparison-model readiness.
- `POST /speech-presence` accepts a PCM WAV body and returns a local Silero VAD speech/no-speech decision for Groq pre-filtering.
- `POST /transcribe?language=en&start_time=0` accepts one `audio/wav` request body and returns `{ text, language, startTime, endTime, source }`.
- `POST /emotion?language=en` accepts 16 kHz PCM WAV and returns the English prediction plus comparison diagnostics.
- `POST /emotion?language=hi&session_id=...` and `POST /emotion?language=te&session_id=...` accept only 16 kHz PCM WAV. Responses include `emotion`, `emotionConfidence`, the four-class `scores` distribution, and measured model inference latency. The session ID is used only to smooth successive audio scores; no transcript is accepted by the endpoint. If the checkpoint is absent or inference fails, ASR continues and the UI reports that emotion is unavailable.

## Hindi/Telugu dataset and training

The multilingual trainer supports either this folder layout:

```powershell
dataset/
  hindi/
    angry/
    happy/
    neutral/
    sad/
  telugu/
    angry/
    happy/
    neutral/
    sad/
```

or a CSV with `audio_path,language,emotion,speaker_id` columns. The optional `speaker_id` is strongly recommended; known speakers are kept within a single split. Relative CSV audio paths resolve from the CSV's directory. Accepted languages are Hindi/`hi` and Telugu/`te`; labels are `angry`, `happy`, `neutral`, and `sad`. Transcripts are neither required nor read.

Validation reports actual file/sample counts, per-language/per-emotion counts, missing files, unsupported labels, invalid and short/silent audio, and missing speaker IDs. Speech is decoded to mono 16 kHz float audio and cropped using the service's Silero VAD. The output contains `dataset_validation.json`, `split_manifest.csv`, the best checkpoint, and a `training_report.json` with accuracy, precision, recall, macro/weighted F1, confusion matrices, per-language results, training history, and a CPU prediction-loop timing measurement. Training requires recordings from both languages and all four classes. It will stop rather than invent missing data or metrics.

The default multilingual backbone is `facebook/wav2vec2-xls-r-300m`, a large multilingual speech encoder. Because the project environment installs CPU-only PyTorch, training and live inference may be slow. The encoder is frozen by default to reduce memory use; benchmark the generated checkpoint on the target machine before describing it as real-time. Training downloads the selected pretrained model from Hugging Face; the dataset and trained checkpoint remain local.

```powershell
cd ai-service
.\.venv\Scripts\python.exe .\train_ser.py `
  --dataset ".\dataset" `
  --output ".\models\hindi_telugu_ser" `
  --model "facebook/wav2vec2-xls-r-300m" `
  --epochs 5
```

For CSV metadata:

```powershell
.\.venv\Scripts\python.exe .\train_ser.py `
  --metadata-csv ".\dataset\metadata.csv" `
  --output ".\models\hindi_telugu_ser" `
  --epochs 5 `
  --batch-size 1
```

For speaker-independent evaluation, include at least three distinct speakers overall and provide IDs for all recordings. If IDs are absent, the trainer warns and stratifies individual recordings; speaker leakage cannot be ruled out. The training command automatically evaluates the held-out test split and saves actual measurements. There is no separate evaluation command because the split manifest and trained split are created together.

The legacy `--ravdess-dir`/`--crema-d-dir` arguments remain supported by `train_ser.py` for the existing English fine-tuning flow. The CPU timing in the report is for the held-out Trainer prediction loop, not a guarantee of live endpoint latency. Use live audio or a representative local benchmark before making a real-time claim.

Hindi/Telugu emotion accuracy cannot be reported until a real labeled dataset has been supplied and the training command has completed. Recording conditions, speaker diversity, accent variation, class balance, and acted-versus-spontaneous speech all affect results.
