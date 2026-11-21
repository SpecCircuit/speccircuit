# Knowledge vault

Git-versioned **markdown** is the durable warm-context store for the platform —
the in-house source of truth behind the `KnowledgeStore` port. Agents write
"gotchas", repo conventions, and warmed context here; each write is recorded in
the event log as a `knowledge_written` event so it is auditable and replayable.

**Obsidian** is a human-facing *view* over these files, not the source of truth —
open this `knowledge/` folder as an Obsidian vault to browse/edit. Replacing
Obsidian with another viewer changes nothing here.

The `.obsidian/` workspace-state folder is gitignored; the `.md` files are
tracked. Review runs write warmed-context notes here through the markdown
adapter; deterministic tests use an isolated temporary vault.
