"""Optional hybrid retrieval: full-text plus local embeddings. Everything here is an extra; the engine core never imports it.

Embeddings come from a local open-source model served by Ollama (never a hosted API). Vectors live in the same SQLite
file as the index, so the index stays one rebuildable file. If anything is missing or broken, search falls back to
full-text and `shmem doctor` says why.
"""
