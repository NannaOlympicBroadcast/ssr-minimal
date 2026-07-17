"""Shared test environment.

Embedding-model downloads are disabled so the Embedder uses its deterministic
hashing backend (the documented offline behaviour) instead of fetching
model2vec weights mid-test.
"""

import os

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
