"""Dawn of Demise autonomous bot package (Python 3.10+ stdlib only)."""

# Install the schema bridge before brain.py imports PersistentKnowledgeStore.
from .persistent_knowledge import PersistentKnowledgeStore as _PersistentKnowledgeStore
from .repository_index_adapter import install as _install_repository_index_adapter

_install_repository_index_adapter(_PersistentKnowledgeStore)
