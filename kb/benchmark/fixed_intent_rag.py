"""Same fixed answer generator with opt-in intent-aware retrieval."""
from kb.intent_rag import AdaptiveRetriever
from .fixed import FixedRAG


class FixedIntentRAG(FixedRAG):
    def execute_fixed(self, run_id, history, oracle_chunk_ids=None):
        self.retriever = AdaptiveRetriever(self.db, self.settings,
            event=lambda kind, value: self.db.event(run_id, kind, value))
        return super().execute_fixed(run_id, history, oracle_chunk_ids)
