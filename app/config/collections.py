"""Tên collection lớp học phần trong `university_db`.

Mặc định `ly_courses`. Đặt `CLASSES_COLLECTION` (env) để trỏ service sang collection khác,
ví dụ khi kiểm thử đồng bộ import mà không đụng dữ liệu thật.
Module này không import pymongo để tests (requirements-dev.txt) dùng được.
"""
import os

CLASSES_COLLECTION = os.getenv("CLASSES_COLLECTION") or "ly_courses"
