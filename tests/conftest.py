"""Test setup. These tests need no Docker, database or model key: the rules, the safety checks and the
web server are plain code. (The reference's end-to-end tests need generated data and Postgres; left out.)"""
import os

os.environ.setdefault("ENV", "test")
