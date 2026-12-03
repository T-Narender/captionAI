import asyncio
import csv
import io
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import torch

SERVICE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE_ROOT))

import main
from ser_labels import SER_ID_TO_LABEL, SER_LABEL_TO_ID
from train_ser_multilingual import (
    AudioRecord,
    TrainingExample,
    classification_metrics,
    load_records,
    _split_for,
    split_examples,
    validate_records,
)
from ser_model import MultilingualSER


class MultilingualLabelTests(unittest.TestCase):
    def test_class_mapping_is_canonical(self):
        self.assertEqual(
            SER_ID_TO_LABEL,
            {0: "angry", 1: "happy", 2: "neutral", 3: "sad"},
        )
        self.assertEqual(SER_LABEL_TO_ID["sad"], 3)

    def test_csv_loader_rejects_bad_label_without_reading_transcript(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            audio_path = root / "audio.wav"
            audio_path.write_bytes(b"")
            metadata = root / "metadata.csv"
            with metadata.open("w", newline="", encoding="utf-8") as file:
                writer = csv.DictWriter(
                    file,
                    fieldnames=("audio_path", "language", "emotion", "speaker_id"),
                )
                writer.writeheader()
                writer.writerow({
                    "audio_path": "audio.wav",
                    "language": "hindi",
                    "emotion": "angry",
                    "speaker_id": "speaker-1",
                })
                writer.writerow({
                    "audio_path": "audio.wav",
                    "language": "telugu",
                    "emotion": "joyful",
                    "speaker_id": "speaker-2",
                })

            records, rejected, total = load_records(None, metadata)

        self.assertEqual(total, 2)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].language, "hi")
        self.assertEqual(records[0].emotion, "angry")
        self.assertEqual(rejected, {"unsupported_label_rows": 1})

    def test_validation_reports_missing_and_short_files_from_real_audio(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            valid_path = root / "valid.wav"
            samples = (np.sin(np.arange(16_000) * 2 * np.pi * 220 / 16_000) * 8000).astype("<i2")
            with wave.open(str(valid_path), "wb") as file:
                file.setnchannels(1)
                file.setsampwidth(2)
                file.setframerate(16_000)
                file.writeframes(samples.tobytes())

            short_path = root / "short.wav"
            with wave.open(str(short_path), "wb") as file:
                file.setnchannels(1)
                file.setsampwidth(2)
                file.setframerate(16_000)
                file.writeframes(samples[:8_000].tobytes())

            records = [
                AudioRecord(valid_path, "hi", "angry", "speaker-1"),
                AudioRecord(root / "missing.wav", "te", "sad", "speaker-2"),
                AudioRecord(short_path, "te", "happy", "speaker-3"),
            ]
            with patch.object(main, "crop_to_speech", side_effect=lambda audio, _rate: audio):
                examples, report = validate_records(records, {}, len(records), root / "output")

        self.assertEqual(len(examples), 1)
        self.assertEqual(report["totalAudioFiles"], 3)
        self.assertEqual(report["issues"]["missing_files"], 1)
        self.assertEqual(report["issues"]["very_short_audio"], 1)

    def test_speaker_independent_split_keeps_each_speaker_in_one_split(self):
        examples = []
        for speaker in ("s1", "s2", "s3", "s4", "s5", "s6"):
            for language in ("hi", "te"):
                for emotion in SER_LABEL_TO_ID:
                    path = Path(f"{speaker}-{language}-{emotion}.wav")
                    examples.append(
                        TrainingExample(
                            path=path,
                            cache_path=path.with_suffix(".npy"),
                            language=language,
                            emotion=emotion,
                            speaker_id=speaker,
                            samples=16_000,
                        )
                    )

        assignments, speaker_split = split_examples(examples, seed=7)

        self.assertTrue(speaker_split)
        for speaker in ("s1", "s2", "s3", "s4", "s5", "s6"):
            speaker_examples = [example for example in examples if example.speaker_id == speaker]
            assigned_splits = {
                _split_for(example, assignments, speaker_split)
                for example in speaker_examples
            }
            self.assertEqual(len(assigned_splits), 1)

    def test_metrics_include_per_class_confusion_matrix(self):
        measured = classification_metrics(
            actual=np.array([0, 1, 2, 3]),
            predicted=np.array([0, 1, 3, 3]),
        )

        self.assertEqual(measured["accuracy"], 0.75)
        self.assertEqual(measured["confusionMatrixLabels"], ["angry", "happy", "neutral", "sad"])
        self.assertEqual(measured["confusionMatrix"][2][3], 1)

    def test_audio_classifier_returns_four_audio_scores(self):
        class FakeFeatureExtractor:
            def __call__(self, samples, sampling_rate, return_tensors, padding):
                values = torch.from_numpy(np.asarray(samples, dtype=np.float32).copy())
                return {"input_values": values.unsqueeze(0)}

        class FakeModel:
            def __call__(self, **_inputs):
                return SimpleNamespace(logits=torch.tensor([[4.0, 3.0, 2.0, 1.0]]))

        classifier = MultilingualSER(FakeFeatureExtractor(), FakeModel())
        result = classifier.classify(np.ones(16_000, dtype=np.float32), 16_000)

        self.assertEqual(set(result["scores"]), {"angry", "happy", "neutral", "sad"})
        self.assertAlmostEqual(sum(result["scores"].values()), 1.0, places=5)


class EmotionEndpointTests(unittest.TestCase):
    @staticmethod
    def make_request(body=b"test-audio"):
        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        return main.Request(
            {
                "type": "http",
                "method": "POST",
                "headers": [(b"content-type", b"audio/wav")],
                "query_string": b"",
            },
            receive,
        )

    @staticmethod
    def make_wav_bytes():
        samples = (np.sin(np.arange(16_000) * 2 * np.pi * 220 / 16_000) * 8000).astype("<i2")
        output = io.BytesIO()
        with wave.open(output, "wb") as file:
            file.setnchannels(1)
            file.setsampwidth(2)
            file.setframerate(16_000)
            file.writeframes(samples.tobytes())
        return output.getvalue()

    def test_hindi_and_telugu_report_unavailable_without_checkpoint(self):
        with (
            patch.object(main, "EMOTION_ENABLED", True),
            patch.object(main, "MULTILINGUAL_EMOTION_MODEL", None),
            patch.object(main, "has_speech_energy", return_value=True),
        ):
            for language in ("hi", "te"):
                result = asyncio.run(
                    main.analyze_emotion(self.make_request(), language=language)
                )
                self.assertTrue(result["supported"])
                self.assertTrue(result["unavailable"])
                self.assertIsNone(result["emotion"])

    def test_valid_language_request_uses_audio_model_and_returns_probabilities(self):
        class FakeMultilingualModel:
            def __init__(self):
                self.received = None

            def classify(self, samples, sample_rate):
                self.received = (samples.copy(), sample_rate)
                return {
                    "emotion": "happy",
                    "confidence": 0.82,
                    "margin": 0.55,
                    "scores": {"angry": 0.05, "happy": 0.82, "neutral": 0.08, "sad": 0.05},
                    "inferenceLatencyMs": 12.5,
                }

        model = FakeMultilingualModel()
        with (
            patch.object(main, "EMOTION_ENABLED", True),
            patch.object(main, "MULTILINGUAL_EMOTION_MODEL", model),
            patch.object(main, "has_speech_energy", return_value=True),
            patch.object(main, "crop_to_speech", side_effect=lambda audio, _rate: audio),
            patch.object(main, "SER_CONFIDENCE_THRESHOLD", 0.6),
            patch.object(main, "SER_MIN_MARGIN", 0.2),
        ):
            result = asyncio.run(
                main.analyze_emotion(
                    self.make_request(body=self.make_wav_bytes()),
                    language="te",
                    session_id="test-audio-only-session",
                )
            )

        self.assertEqual(result["emotion"], "happy")
        self.assertAlmostEqual(result["scores"]["happy"], 0.82, places=4)
        self.assertEqual(model.received[1], 16_000)
        self.assertEqual(model.received[0].ndim, 1)

    def test_low_confidence_prediction_is_not_forced(self):
        class FakeMultilingualModel:
            def classify(self, _samples, _sample_rate):
                return {
                    "emotion": "angry",
                    "confidence": 0.35,
                    "margin": 0.05,
                    "scores": {"angry": 0.35, "happy": 0.30, "neutral": 0.20, "sad": 0.15},
                    "inferenceLatencyMs": 9.0,
                }

        with (
            patch.object(main, "EMOTION_ENABLED", True),
            patch.object(main, "MULTILINGUAL_EMOTION_MODEL", FakeMultilingualModel()),
            patch.object(main, "has_speech_energy", return_value=True),
            patch.object(main, "crop_to_speech", side_effect=lambda audio, _rate: audio),
            patch.object(main, "SER_CONFIDENCE_THRESHOLD", 0.6),
            patch.object(main, "SER_MIN_MARGIN", 0.2),
        ):
            result = asyncio.run(
                main.analyze_emotion(
                    self.make_request(body=self.make_wav_bytes()),
                    language="hi",
                    session_id="low-confidence-session",
                )
            )

        self.assertTrue(result["uncertain"])
        self.assertIsNone(result["emotion"])
        self.assertIn("angry", result["scores"])

    def test_silent_audio_is_reported_as_insufficient(self):
        with patch.object(main, "has_speech_energy", return_value=False):
            result = asyncio.run(
                main.analyze_emotion(self.make_request(), language="hi")
            )

        self.assertTrue(result["insufficientAudio"])
        self.assertIsNone(result["emotion"])

    def test_invalid_wav_is_a_client_error(self):
        with self.assertRaises(main.HTTPException) as raised:
            asyncio.run(
                main.analyze_emotion(
                    self.make_request(body=b"not a wav file"),
                    language="hi",
                )
            )

        self.assertEqual(raised.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
