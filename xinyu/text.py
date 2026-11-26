"""Clean and mask exported messages."""

import re

MENTION = re.compile(r"<[@#][!&]?\d+>|@(everyone|here)\b", re.IGNORECASE)
URL = re.compile(r"https?://\S+", re.IGNORECASE)
INVITE = re.compile(r"\b(?:discord\.gg|discord(?:app)?\.com/invite)/[A-Za-z0-9-]+", re.IGNORECASE)
EMAIL = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
PHONE = re.compile(r"(?<!\d)(?:\+33|0)\s?[1-9](?:[\s.-]?\d{2}){4}(?!\d)")
ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
PLACEHOLDER = re.compile(r"\[(?:lien|invitation|email|mention|téléphone)\]")


def is_placeholder_only(text):
    return bool(PLACEHOLDER.search(text)) and not PLACEHOLDER.sub("", text).strip()


def clean_text(text):
    text = ZERO_WIDTH.sub("", text)
    text = CONTROL.sub("", text)
    text = URL.sub("[lien]", text)
    text = INVITE.sub("[invitation]", text)
    text = EMAIL.sub("[email]", text)
    text = MENTION.sub("[mention]", text)
    text = PHONE.sub("[téléphone]", text)
    return text.strip()
