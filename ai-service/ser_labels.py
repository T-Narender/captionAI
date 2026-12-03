"""Canonical labels shared by multilingual SER training and inference."""

SER_LABELS = ("angry", "happy", "neutral", "sad")
SER_LABEL_TO_ID = {label: index for index, label in enumerate(SER_LABELS)}
SER_ID_TO_LABEL = {index: label for label, index in SER_LABEL_TO_ID.items()}

SER_LABEL_ALIASES = {
    "ang": "angry",
    "angry": "angry",
    "hap": "happy",
    "happy": "happy",
    "happiness": "happy",
    "neu": "neutral",
    "neutral": "neutral",
    "sad": "sad",
}

SER_LANGUAGE_ALIASES = {
    "hi": "hi",
    "hindi": "hi",
    "te": "te",
    "telugu": "te",
}


def normalize_emotion_label(label: str) -> str | None:
    return SER_LABEL_ALIASES.get(label.strip().lower())


def normalize_ser_language(language: str) -> str | None:
    return SER_LANGUAGE_ALIASES.get(language.strip().lower())
