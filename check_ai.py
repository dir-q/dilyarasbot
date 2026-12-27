"""Проверка ключа Gemini: python check_ai.py. Сам ключ на экран не выводится."""
import logging
import os

from bot import ai

logging.basicConfig(level=logging.INFO)
if not ai.enabled():
    print("GEMINI_API_KEY не задан. Бот работает на правилах, это нормально.")
else:
    result = ai.understand("маган еки адамга бирдене, острое емес, 5000 тенге")
    print("Модель", os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite"), "ответила:" if result else "не ответила, причина выше.", result)
