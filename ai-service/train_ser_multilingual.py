"""Fine-tune a multilingual audio classifier using Hindi/Telugu audio labels.

The training input is audio plus language/emotion/speaker metadata only. No
transcripts are read or passed to the model.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import random
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from ser_labels import (
    SER_ID_TO_LABEL,
    SER_LABELS,
    SER_LABEL_TO_ID,
    normalize_emotion_label,
    normalize_ser_language,
)

SAMPLE_RATE = int(os.getenv("SER_SAMPLE_RATE", "16000"))
MIN_AUDIO_SECONDS = 1.0
LANGUAGES = ("hi", "te")
SPLIT_RATIOS = {"train": 0.70, "validation": 0.15, "test": 0.15}
AUDIO_EXTENSIONS = {".wav", ".mp3", ".ogg", ".flac", ".m4a", ".webm", ".mp4"}


@dataclass(frozen=True)
class AudioRecord:
    path: Path
    language: str
    emotion: str
    speaker_id: str | None


@dataclass(frozen=True)
class TrainingExample:
    path: Path
    cache_path: Path
    language: str
    emotion: str
    speaker_id: str | None
    samples: int


def _record_from_fields(
    audio_path: str,
    language_value: str,
    emotion_value: str,
    speaker_value: str,
    base_dir: Path,
) -> tuple[AudioRecord | None, str | None]:
    path_text = str(audio_path or "").strip()
    if not path_text:
        return None, "missing_path"

    raw_path = Path(path_text).expanduser()
    path = raw_path if raw_path.is_absolute() else base_dir / raw_path
    language = normalize_ser_language(str(language_value or ""))
    if language is None:
        return None, "unsupported_language"
    emotion = normalize_emotion_label(str(emotion_value or ""))
    if emotion is None:
        return None, "unsupported_label"
    if path.suffix.lower() not in AUDIO_EXTENSIONS:
        return None, "unsupported_audio_format"
    return AudioRecord(path.resolve(), language, emotion, str(speaker_value or "").strip() or None), None


def load_records(dataset_dir: Path | None, metadata_csv: Path | None) -> tuple[list[AudioRecord], dict[str, int], int]:
    records: list[AudioRecord] = []
    rejected: Counter[str] = Counter()
    total_files = 0

    if metadata_csv:
        with metadata_csv.open("r", encoding="utf-8-sig", newline="") as metadata_file:
            reader = csv.DictReader(metadata_file)
            required_columns = {"audio_path", "language", "emotion"}
            if not reader.fieldnames or not required_columns.issubset(reader.fieldnames):
                raise ValueError(
                    "Metadata CSV must contain audio_path, language, and emotion columns"
                )
            for row_number, row in enumerate(reader, start=2):
                total_files += 1
                record, error = _record_from_fields(
                    row.get("audio_path", ""),
                    row.get("language", ""),
                    row.get("emotion", ""),
                    row.get("speaker_id", ""),
                    metadata_csv.parent,
                )
                if error:
                    rejected[f"{error}_rows"] += 1
                    print(f"CSV row {row_number}: {error}", file=sys.stderr)
                elif record is not None:
                    records.append(record)
    elif dataset_dir:
        for path in sorted(dataset_dir.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in AUDIO_EXTENSIONS:
                continue
            total_files += 1
            emotion_value = path.parent.name
            language_value = path.parent.parent.name
            record, error = _record_from_fields(
                str(path),
                language_value,
                emotion_value,
                "",
                dataset_dir,
            )
            if error:
                rejected[f"{error}_files"] += 1
                print(f"{path}: {error}", file=sys.stderr)
            elif record is not None:
                records.append(record)
    else:
        raise ValueError("Provide either --dataset or --metadata-csv")

    return records, dict(rejected), total_files


def _decode_audio(path: Path) -> np.ndarray:
    from faster_whisper.audio import decode_audio

    samples = np.asarray(decode_audio(str(path), sampling_rate=SAMPLE_RATE), dtype=np.float32)
    if samples.ndim == 2:
        samples = samples.mean(axis=0 if samples.shape[0] < samples.shape[1] else 1)
    samples = samples.reshape(-1)
    if not samples.size or not np.isfinite(samples).all():
        raise ValueError("audio is empty or contains non-finite samples")
    peak = float(np.max(np.abs(samples)))
    if peak < 1e-5:
        raise ValueError("audio is silent")
    if peak > 1.0:
        samples = samples / peak
    return samples


def validate_records(
    records: list[AudioRecord],
    rejected: dict[str, int],
    total_files: int,
    output_dir: Path,
) -> tuple[list[TrainingExample], dict[str, Any]]:
    from main import crop_to_speech

    issue_counts: Counter[str] = Counter(rejected)
    issue_paths: list[dict[str, str]] = []
    examples: list[TrainingExample] = []
    cache_dir = output_dir.parent / f"{output_dir.name}-audio-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    for record in records:
        if not record.path.is_file():
            issue_counts["missing_files"] += 1
            issue_paths.append({"path": str(record.path), "issue": "missing_file"})
            continue

        try:
            samples = _decode_audio(record.path)
        except Exception as error:
            issue_name = (
                "silent_audio"
                if isinstance(error, ValueError) and str(error) == "audio is silent"
                else "invalid_audio"
            )
            issue_counts[issue_name] += 1
            issue_paths.append({"path": str(record.path), "issue": issue_name})
            continue

        if samples.size / SAMPLE_RATE < MIN_AUDIO_SECONDS:
            issue_counts["very_short_audio"] += 1
            issue_paths.append({"path": str(record.path), "issue": "shorter_than_1_second"})
            continue

        speech = crop_to_speech(samples, SAMPLE_RATE)
        if speech is None:
            issue_counts["no_speech_after_vad"] += 1
            issue_paths.append({"path": str(record.path), "issue": "no_speech_after_vad"})
            continue

        stat = record.path.stat()
        cache_key = f"{record.path.resolve()}:{stat.st_size}:{stat.st_mtime_ns}:ser-v1"
        cache_name = hashlib.sha256(cache_key.encode("utf-8")).hexdigest() + ".npy"
        cache_path = cache_dir / cache_name
        if not cache_path.exists():
            np.save(cache_path, np.asarray(speech, dtype=np.float32), allow_pickle=False)
        examples.append(
            TrainingExample(
                path=record.path,
                cache_path=cache_path,
                language=record.language,
                emotion=record.emotion,
                speaker_id=record.speaker_id,
                samples=int(speech.size),
            )
        )

    missing_speaker_ids = sum(example.speaker_id is None for example in examples)
    language_emotion_counts = {
        language: {
            emotion: sum(
                example.language == language and example.emotion == emotion
                for example in examples
            )
            for emotion in SER_LABELS
        }
        for language in LANGUAGES
    }
    summary = {
        "totalAudioFiles": total_files,
        "usableSamples": len(examples),
        "languageCounts": {
            language: sum(example.language == language for example in examples)
            for language in LANGUAGES
        },
        "languageEmotionCounts": language_emotion_counts,
        "emotionCounts": {
            emotion: sum(example.emotion == emotion for example in examples)
            for emotion in SER_LABELS
        },
        "missingSpeakerIds": missing_speaker_ids,
        "issues": dict(sorted(issue_counts.items())),
        "issueFiles": issue_paths,
        "sampleRateHz": SAMPLE_RATE,
        "minimumAudioSeconds": MIN_AUDIO_SECONDS,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "dataset_validation.json").write_text(
        json.dumps(summary, indent=2),
        encoding="utf-8",
    )
    print(json.dumps({key: value for key, value in summary.items() if key != "issueFiles"}, indent=2))
    return examples, summary


def _stratum(example: TrainingExample) -> str:
    return f"{example.language}:{example.emotion}"


def split_examples(
    examples: list[TrainingExample],
    seed: int,
) -> tuple[dict[str, str], bool]:
    """Split by speaker when possible; otherwise stratify individual clips."""
    rng = random.Random(seed)
    has_speaker_ids = any(example.speaker_id for example in examples)
    assignments: dict[str, str] = {}

    if has_speaker_ids:
        groups: dict[str, list[TrainingExample]] = defaultdict(list)
        for example in examples:
            speaker_key = str(example.speaker_id) if example.speaker_id else str(example.path)
            groups[speaker_key].append(example)
        speakers = list(groups)
        if len(speakers) < 3:
            raise ValueError("At least three distinct speaker IDs are required for speaker-independent splits")

        rng.shuffle(speakers)
        speakers.sort(key=lambda speaker: len(groups[speaker]), reverse=True)
        stratum_totals = Counter(_stratum(example) for example in examples)
        split_counts = {name: Counter() for name in SPLIT_RATIOS}
        split_sizes = Counter()

        for position, speaker in enumerate(speakers):
            speaker_examples = groups[speaker]
            strata = Counter(_stratum(example) for example in speaker_examples)
            if position < len(SPLIT_RATIOS):
                split_name = tuple(SPLIT_RATIOS)[position]
            else:
                costs: dict[str, float] = {}
                for candidate, ratio in SPLIT_RATIOS.items():
                    cost = 0.0
                    for stratum, total in stratum_totals.items():
                        target = total * ratio
                        actual = split_counts[candidate][stratum] + strata[stratum]
                        cost += ((actual - target) / max(total, 1)) ** 2
                    size_target = len(examples) * ratio
                    actual_size = split_sizes[candidate] + len(speaker_examples)
                    cost += 0.5 * ((actual_size - size_target) / max(len(examples), 1)) ** 2
                    costs[candidate] = cost
                minimum = min(costs.values())
                tied = [name for name, cost in costs.items() if math.isclose(cost, minimum)]
                split_name = rng.choice(tied)

            assignments[speaker] = split_name
            split_counts[split_name].update(strata)
            split_sizes[split_name] += len(speaker_examples)
        return assignments, True

    print(
        "WARNING: speaker IDs are missing; known speakers are grouped, but recordings "
        "without IDs are split individually and may leak speaker identity.",
        file=sys.stderr,
    )
    strata: dict[str, list[TrainingExample]] = defaultdict(list)
    for index, example in enumerate(examples):
        strata[_stratum(example)].append(example)

    for stratum, items in strata.items():
        rng.shuffle(items)
        if len(items) >= 3:
            test_count = max(1, round(len(items) * SPLIT_RATIOS["test"]))
            validation_count = max(1, round(len(items) * SPLIT_RATIOS["validation"]))
            train_count = len(items) - test_count - validation_count
            for index, example in enumerate(items):
                split_name = (
                    "train" if index < train_count
                    else "validation" if index < train_count + validation_count
                    else "test"
                )
                assignments[str(example.path)] = split_name
        else:
            for example in items:
                split_name = "train"
                assignments[str(example.path)] = split_name
    return assignments, False


def _split_for(example: TrainingExample, assignments: dict[str, str], speaker_split: bool) -> str:
    key = (str(example.speaker_id) if example.speaker_id else str(example.path)) if speaker_split else str(example.path)
    return assignments[key]


def classification_metrics(actual: np.ndarray, predicted: np.ndarray) -> dict[str, Any]:
    matrix = np.zeros((len(SER_LABELS), len(SER_LABELS)), dtype=np.int64)
    for truth, guess in zip(actual, predicted):
        matrix[int(truth), int(guess)] += 1

    report: dict[str, dict[str, float | int]] = {}
    recalls: list[float] = []
    f1_scores: list[float] = []
    weighted_f1_sum = 0.0
    total = int(matrix.sum())
    for index, label in enumerate(SER_LABELS):
        true_positive = int(matrix[index, index])
        support = int(matrix[index, :].sum())
        predicted_count = int(matrix[:, index].sum())
        precision = true_positive / predicted_count if predicted_count else 0.0
        recall = true_positive / support if support else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        report[label] = {
            "precision": precision,
            "recall": recall,
            "f1": f1,
            "support": support,
        }
        recalls.append(recall)
        f1_scores.append(f1)
        weighted_f1_sum += f1 * support

    return {
        "samples": total,
        "accuracy": float(np.mean(predicted == actual)) if total else 0.0,
        "macroPrecision": float(np.mean([
            report[label]["precision"] for label in SER_LABELS
        ])),
        "macroRecall": float(np.mean(recalls)),
        "macroF1": float(np.mean(f1_scores)),
        "weightedF1": weighted_f1_sum / total if total else 0.0,
        "perClass": report,
        "confusionMatrix": matrix.tolist(),
        "confusionMatrixLabels": list(SER_LABELS),
    }


class CachedAudioDataset:
    def __init__(self, examples: list[TrainingExample], feature_extractor: Any):
        self.examples = examples
        self.feature_extractor = feature_extractor

    def __len__(self) -> int:
        return len(self.examples)

    def __getitem__(self, index: int) -> dict[str, Any]:
        example = self.examples[index]
        samples = np.load(example.cache_path, mmap_mode="r")
        features = self.feature_extractor(
            np.asarray(samples, dtype=np.float32),
            sampling_rate=SAMPLE_RATE,
            return_attention_mask=True,
        )
        return {
            "input_values": features.input_values[0],
            "attention_mask": features.attention_mask[0],
            "labels": SER_LABEL_TO_ID[example.emotion],
        }


def _metrics_for_trainer(prediction: Any) -> dict[str, float]:
    logits = prediction.predictions[0] if isinstance(prediction.predictions, tuple) else prediction.predictions
    predicted = np.argmax(logits, axis=-1)
    actual = prediction.label_ids
    measured = classification_metrics(actual, predicted)
    return {
        "accuracy": measured["accuracy"],
        "macro_f1": measured["macroF1"],
        "weighted_f1": measured["weightedF1"],
        "macro_recall": measured["macroRecall"],
    }


def _write_split_manifest(output_dir: Path, examples: list[TrainingExample], assignments: dict[str, str], speaker_split: bool) -> None:
    with (output_dir / "split_manifest.csv").open("w", newline="", encoding="utf-8") as manifest_file:
        writer = csv.writer(manifest_file)
        writer.writerow(("audio_path", "language", "emotion", "speaker_id", "split"))
        for example in sorted(examples, key=lambda item: str(item.path)):
            writer.writerow(
                (
                    str(example.path),
                    example.language,
                    example.emotion,
                    example.speaker_id or "",
                    _split_for(example, assignments, speaker_split),
                )
            )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--dataset", type=Path, help="Directory with language/emotion folders")
    source.add_argument("--metadata-csv", type=Path, help="CSV with audio_path,language,emotion[,speaker_id]")
    parser.add_argument("--output", "--output-dir", type=Path, default=Path("models/hindi_telugu_ser"))
    parser.add_argument("--model", default="facebook/wav2vec2-xls-r-300m")
    parser.add_argument("--epochs", type=float, default=5)
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--learning-rate", type=float, default=1e-5)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--unfreeze-encoder", action="store_true")
    args = parser.parse_args()

    if args.epochs <= 0 or args.batch_size < 1 or args.learning_rate <= 0:
        parser.error("epochs, batch-size, and learning-rate must be positive")
    if SAMPLE_RATE not in {8000, 16000}:
        parser.error("SER_SAMPLE_RATE must be either 8000 or 16000 Hz for Silero VAD")
    if args.dataset and not args.dataset.is_dir():
        parser.error(f"dataset directory does not exist: {args.dataset}")
    if args.metadata_csv and not args.metadata_csv.is_file():
        parser.error(f"metadata CSV does not exist: {args.metadata_csv}")

    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    records, initial_rejections, total_files = load_records(args.dataset, args.metadata_csv)
    examples, validation_report = validate_records(
        records,
        initial_rejections,
        total_files,
        args.output,
    )
    if not examples:
        parser.error("no valid speech recordings found; see dataset_validation.json")
    if {example.language for example in examples} != set(LANGUAGES):
        parser.error("the validated dataset must contain both Hindi and Telugu audio")
    if {example.emotion for example in examples} != set(SER_LABELS):
        parser.error("the validated dataset must contain all four emotion classes")

    assignments, speaker_split = split_examples(examples, args.seed)
    split_examples_by_name = {
        name: [
            example for example in examples
            if _split_for(example, assignments, speaker_split) == name
        ]
        for name in SPLIT_RATIOS
    }
    train_counts = Counter(example.emotion for example in split_examples_by_name["train"])
    if set(train_counts) != set(SER_LABELS):
        parser.error(f"training split is missing an emotion class: {dict(train_counts)}")
    train_languages = {example.language for example in split_examples_by_name["train"]}
    if train_languages != set(LANGUAGES):
        parser.error(f"training split must contain both languages: {sorted(train_languages)}")
    train_strata = {
        (example.language, example.emotion)
        for example in split_examples_by_name["train"]
    }
    missing_train_strata = sorted(
        (language, emotion)
        for language in LANGUAGES
        for emotion in SER_LABELS
        if (language, emotion) not in train_strata
    )
    if missing_train_strata:
        parser.error(f"training split is missing language/emotion classes: {missing_train_strata}")
    if not split_examples_by_name["validation"] or not split_examples_by_name["test"]:
        parser.error("validation and test splits must each contain at least one sample")

    all_speakers = {example.speaker_id for example in examples if example.speaker_id}
    print(f"Speaker-independent split: {speaker_split}")
    print(f"Distinct speaker IDs: {len(all_speakers)}")
    for split_name, split in split_examples_by_name.items():
        by_language = {
            language: sum(example.language == language for example in split)
            for language in LANGUAGES
        }
        print(f"{split_name}: {len(split)} samples; languages={by_language}")

    _write_split_manifest(args.output, examples, assignments, speaker_split)

    import torch
    from torch.nn import functional as F
    from transformers import (
        AutoFeatureExtractor,
        AutoModelForAudioClassification,
        DataCollatorWithPadding,
        EarlyStoppingCallback,
        Trainer,
        TrainingArguments,
        set_seed,
    )

    set_seed(args.seed)
    feature_extractor = AutoFeatureExtractor.from_pretrained(args.model)
    feature_sample_rate = getattr(feature_extractor, "sampling_rate", None)
    if feature_sample_rate is not None and feature_sample_rate != SAMPLE_RATE:
        parser.error(
            f"SER_SAMPLE_RATE is {SAMPLE_RATE}, but the selected model expects "
            f"{feature_sample_rate} Hz"
        )
    model = AutoModelForAudioClassification.from_pretrained(
        args.model,
        num_labels=len(SER_LABELS),
        id2label=SER_ID_TO_LABEL,
        label2id=SER_LABEL_TO_ID,
        ignore_mismatched_sizes=True,
    )
    model.config.id2label = SER_ID_TO_LABEL
    model.config.label2id = SER_LABEL_TO_ID
    model.config.problem_type = "single_label_classification"
    model.config.sample_rate = SAMPLE_RATE
    if not args.unfreeze_encoder:
        for parameter in model.base_model.parameters():
            parameter.requires_grad = False

    class_weights = torch.tensor(
        [
            len(split_examples_by_name["train"]) / (len(SER_LABELS) * train_counts[label])
            for label in SER_LABELS
        ],
        dtype=torch.float32,
    )

    class WeightedTrainer(Trainer):
        def compute_loss(self, model, inputs, return_outputs=False, num_items_in_batch=None):
            labels = inputs.pop("labels")
            outputs = model(**inputs)
            weights = class_weights.to(outputs.logits.device)
            loss = F.cross_entropy(outputs.logits, labels, weight=weights)
            return (loss, outputs) if return_outputs else loss

    training_args = TrainingArguments(
        output_dir=str(args.output / "checkpoints"),
        num_train_epochs=args.epochs,
        learning_rate=args.learning_rate,
        weight_decay=0.01,
        warmup_ratio=0.1,
        per_device_train_batch_size=args.batch_size,
        per_device_eval_batch_size=1,
        gradient_accumulation_steps=2,
        eval_strategy="epoch",
        save_strategy="epoch",
        logging_strategy="epoch",
        load_best_model_at_end=True,
        metric_for_best_model="macro_f1",
        greater_is_better=True,
        save_total_limit=2,
        save_only_model=True,
        report_to="none",
        seed=args.seed,
        data_seed=args.seed,
        dataloader_num_workers=0,
        gradient_checkpointing=args.unfreeze_encoder,
        use_cpu=True,
    )
    trainer = WeightedTrainer(
        model=model,
        args=training_args,
        data_collator=DataCollatorWithPadding(
            feature_extractor,
            padding=True,
            return_tensors="pt",
        ),
        train_dataset=CachedAudioDataset(
            split_examples_by_name["train"],
            feature_extractor,
        ),
        eval_dataset=CachedAudioDataset(
            split_examples_by_name["validation"],
            feature_extractor,
        ),
        compute_metrics=_metrics_for_trainer,
        callbacks=[EarlyStoppingCallback(early_stopping_patience=2)],
    )

    trainer.train()
    test_dataset = CachedAudioDataset(split_examples_by_name["test"], feature_extractor)
    inference_started = time.perf_counter()
    prediction = trainer.predict(test_dataset, metric_key_prefix="test")
    elapsed_seconds = time.perf_counter() - inference_started
    test_logits = (
        prediction.predictions[0]
        if isinstance(prediction.predictions, tuple)
        else prediction.predictions
    )
    predicted_ids = np.argmax(test_logits, axis=-1)
    actual_ids = prediction.label_ids
    overall_metrics = classification_metrics(actual_ids, predicted_ids)
    by_language: dict[str, Any] = {}
    for language in LANGUAGES:
        indices = [
            index for index, example in enumerate(split_examples_by_name["test"])
            if example.language == language
        ]
        if indices:
            by_language[language] = classification_metrics(
                actual_ids[indices],
                predicted_ids[indices],
            )
        else:
            by_language[language] = {"samples": 0, "accuracy": None, "macroF1": None}

    trainer.save_model(str(args.output))
    feature_extractor.save_pretrained(str(args.output))
    (args.output / "labels.json").write_text(
        json.dumps({str(index): label for index, label in SER_ID_TO_LABEL.items()}, indent=2),
        encoding="utf-8",
    )
    report = {
        "baseModel": args.model,
        "languages": list(LANGUAGES),
        "labels": {str(index): label for index, label in SER_ID_TO_LABEL.items()},
        "seed": args.seed,
        "speakerIndependentSplit": (
            speaker_split and validation_report["missingSpeakerIds"] == 0
        ),
        "speakerGroupedSplitUsed": speaker_split,
        "dataset": validation_report,
        "splits": {
            name: {
                "samples": len(split),
                "speakers": len({example.speaker_id for example in split if example.speaker_id}),
            }
            for name, split in split_examples_by_name.items()
        },
        "testMetrics": {
            "overall": overall_metrics,
            "byLanguage": by_language,
        },
        "testInference": {
            "elapsedSeconds": elapsed_seconds,
            "millisecondsPerSample": (
                elapsed_seconds * 1000 / len(split_examples_by_name["test"])
            ),
            "device": "cpu",
            "note": "Includes the Trainer prediction loop; benchmark live endpoint latency separately.",
        },
        "featureEncoderFrozen": not args.unfreeze_encoder,
        "trainingLog": trainer.state.log_history,
    }
    (args.output / "training_report.json").write_text(
        json.dumps(report, indent=2),
        encoding="utf-8",
    )
    print(json.dumps(report, indent=2))
    print(f"Fine-tuned model saved to: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
