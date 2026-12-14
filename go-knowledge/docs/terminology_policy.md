# Terminology policy

1. **No forced 1-to-1 translation.** Each Term carries its own
   `translation_status`: `exact_equivalent`, `near_equivalent`,
   `partial_equivalent`, `descriptive_only`, `no_established_equivalent`,
   `ambiguous`, `unverified`.
2. **Descriptive English glosses never become canonical terms.** Validator
   rejects `language != zh` + `term_type=canonical` + `descriptive_only`.
   Example: 挤 has no established English headword — `angle wedge` is
   `descriptive_gloss`; `squeeze` is recorded as a **deprecated** (wrong)
   mapping pointing away from squeeze-tesuji （滚包）.
3. **Chinese canonical forms are preserved** even with no English/Japanese
   equivalent (e.g. 抱吃/门吃 are descriptive-only in English).
4. **Duplicate canonical surface+language across concepts** is allowed only
   when every such term is `partial_equivalent`/`ambiguous` (e.g. 靠/碰 both
   map to English `contact play`; 夹 is `ambiguous` between clamp and pincer).
5. **Scope differences are written into `usage_notes`** and the concept's
   `common_misconceptions`: snapback vs 倒扑 (tiger's mouth definitional in
   strict Chinese teaching, prototypical in English), thickness vs influence
   for 厚势 (disputed, both preserved), inside-liberties umbrella mismatch,
   yose narrower than 官子.
6. **Normalization**: lookup uses casefolded, space/hyphen-stripped forms;
   traditional forms normalize to simplified (`倒撲` → `倒扑` via
   `normalized_form`). IDs are stable and name-independent.

Verification method: batch web research against Sensei's Library term pages
plus its Chinese/Japanese glossaries, GoMagic glossary, and Chinese/Japanese
Wikipedia entries for 扑/倒脱靴/ウッテガエシ — see `sources.jsonl`. Terms whose
scope could not be verified are kept `draft`, not invented.
