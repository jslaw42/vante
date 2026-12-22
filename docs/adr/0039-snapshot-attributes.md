# A later run replaces an adapter's snapshot attributes

When a run returns an entity vante already knows, the store adds the attributes the entity lacks and keeps every value it has. That suits attributes that rarely change. It is wrong for open ports: the first answer would stand forever, and a port closed months ago would look open.

An adapter's manifest can name **snapshot attributes**. A later run of the same adapter replaces them as a set, including values that are now absent, and records when they were observed. An earlier observation never replaces a later one. No other adapter may write them. Every earlier answer stays in its run's artifact, so nothing is lost as evidence.

All other attributes keep the existing rule.

## Considered Options

- Replace attributes on every run: a source with a poorer answer would erase or change what another source recorded.
- Date every attribute name: the entity would grow with each run, and agents would have to work out which values are current.
- Make ports and services entities: they change weekly and lead nowhere new in the graph.
