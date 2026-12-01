"""The analysis views' query language and the filters it compiles to.

`keyword_query` parses the keyword box, `code_lookup` places its `code:`
references in a project's codebook, and `survey_answers` reads and filters by
survey answers. `EmbeddingRepository` runs them.

Deliberately empty, like `app.db`: `app.schemas` imports `keyword_query`, and
re-exporting the others here would pull the ORM tables into every schema
import.
"""
