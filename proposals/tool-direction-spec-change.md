# Proposed change to spec 90, [CXC-MCP-TOOL-DECLARATION] (text for the spec writer)

Why: `fingerprint_template_store.delete_fingerprint_template_by_id` permanently deletes a stored template
and is declared `read`. The node's `command-direction` already names this tool for relabelling "when their
Wave-2b legs reconcile"; the leg landed and nothing checked that the relabel happened. The node does not
say what `read` forbids, and requires no check of a declaration against what the tool does.

## Add: two properties

- read-changes-nothing: (MUST, testable) a `read` tool changes nothing: no stored file, no state a later
  answer depends on, no command to a device, and no publish other than its query and the responder's
  correlated reply. A tool that changes something and answers over a correlated query is `command`; one
  that only publishes is `write`. `idempotent: true` does not make a tool a `read`. `read` says nothing
  about sensitivity: a `read` may return private data (a biometric template), so a grant of `read` tools
  is not a grant of harmless tools.
- direction-checked: (MUST, testable) the test suite finds every declared tool, both in the source and on
  the loaded plug-in classes, and calls every `read` tool against seeded state. The suite fails if a call
  changes anything named in `read-changes-nothing`, if a `read` tool has no probe, or if the two lists of
  tools differ. It carries a planted destructive `read` that it must report. A declaration that fails is
  refused at the merge gate; the router cannot judge a tool's body at load time.

## Replace: the last sentence of `command-direction`

Old: "Two tools relabel to `command` when their Wave-2b legs reconcile: `document_store.store` and
`fingerprint_template_store.delete`."

New: "`fingerprint_template_store.delete_fingerprint_template_by_id` is `command`. The other tool once
named here, `document_store.store`, left the tree with the storage consolidation."
