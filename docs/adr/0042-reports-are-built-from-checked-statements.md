# Reports are built from statements vante has checked

A report leaves vante. Its reader can't look anything up, so a sentence without a source, or a claim that reads like a fact, does lasting harm. ADR-0003 requires that every statement can be cited, and an LLM that writes free text can't guarantee it.

**The report agent submits statements, not a document.** A statement is plain text plus the entities, relations and claims it rests on. vante refuses one that rests on nothing, on something outside the report's scope or on a rejected claim. It looks up the evidence itself, so the model can't cite the wrong record or invent one. Relations therefore need no vante ID.

**The text refers to stored values, and vante fills them in.** An address or a name comes from the store, not from the model's memory of it. Text that contains an address outside such a reference is refused.

**vante decides the label and writes the file.** A statement is as strong as the weakest thing it rests on, so one proposed claim makes all of it unconfirmed. vante writes the lists of claims, limits and sources without a model. It escapes everything else, so neither the model nor a hostile page can put a link or an image into the file.

**The report agent reads only facts and proposed claims.** Artifact text, the brief and specialist reports can hold conclusions nobody reviewed. A hostile page can still influence the wording through a stored value, but it can't add a source or change a label (ADR-0034).

The checks don't prove that the wording matches the facts. The report says so, and lists the facts for comparison.

## Considered Options

- Free Markdown, with the IDs checked afterwards: it reads more naturally, but a check can't tell which sentence an ID supports, or notice one that has none.
- Free Markdown, with a second model that judges each sentence: probabilistic, twice the cost, and open to the same hostile text. It could be added on top later.
- A template without a model: every line is correct, but it only repeats the export and leaves the reader to find what matters.
- Vante IDs for relations: a merge can fold two relations into one, so the IDs would need redirects, only to cite something that evidence already identifies.
