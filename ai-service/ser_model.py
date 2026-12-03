"""CPU-only inference wrapper for a locally fine-tuned multilingual SER model."""

from __future__ import annotations

import time
from pathlib import Path
from threading import Lock
from typing import Any

import numpy as np

from ser_labels import SER_ID_TO_LABEL, SER_LABELS, normalize_emotion_label


class MultilingualSER:
    def __init__(self, feature_extractor: Any, model: Any):
        self.feature_extractor = feature_extractor
        self.model = model
        self.lock = Lock()

    @classmethod
    def load(cls, model_path: Path, expected_sample_rate: int) -> "MultilingualSER":
        from transformers import AutoFeatureExtractor, AutoModelForAudioClassification

        feature_extractor = AutoFeatureExtractor.from_pretrained(
            str(model_path),
            local_files_only=True,
        )
        feature_sample_rate = getattr(feature_extractor, "sampling_rate", None)
        if feature_sample_rate is not None and feature_sample_rate != expected_sample_rate:
            raise ValueError(
                f"SER_SAMPLE_RATE is {expected_sample_rate}, but the checkpoint expects "
                f"{feature_sample_rate} Hz"
            )
        model = AutoModelForAudioClassification.from_pretrained(
            str(model_path),
            local_files_only=True,
        )
        configured_labels = {
            int(index): normalize_emotion_label(str(label))
            for index, label in model.config.id2label.items()
        }
        expected_labels = {index: label for index, label in SER_ID_TO_LABEL.items()}
        if configured_labels != expected_labels:
            raise ValueError(
                f"SER checkpoint label mapping must be {expected_labels}; "
                f"found {configured_labels}"
            )
        model.to("cpu")
        model.eval()
        return cls(feature_extractor, model)

    def classify(self, samples: np.ndarray, sample_rate: int) -> dict[str, Any]:
        import torch

        started = time.perf_counter()
        features = self.feature_extractor(
            samples,
            sampling_rate=sample_rate,
            return_tensors="pt",
            padding=True,
        )
        inputs = {name: value.to("cpu") for name, value in features.items()}
        with self.lock, torch.inference_mode():
            logits = self.model(**inputs).logits
            probabilities = torch.softmax(logits[0], dim=-1).cpu().tolist()

        scores = {
            SER_ID_TO_LABEL[index]: float(probabilities[index])
            for index in range(len(SER_LABELS))
        }
        label = max(scores, key=scores.get)
        sorted_scores = sorted(scores.values(), reverse=True)
        margin = sorted_scores[0] - sorted_scores[1] if len(sorted_scores) > 1 else sorted_scores[0]
        return {
            "emotion": label,
            "confidence": scores[label],
            "margin": margin,
            "scores": scores,
            "inferenceLatencyMs": round((time.perf_counter() - started) * 1000, 2),
        }
