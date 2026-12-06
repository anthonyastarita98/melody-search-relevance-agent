# Each strategy has its own index

A strategy and its index are created together and deleted together. The index is separate from the shared catalog. An edit updates that strategy's API in the strategy library and leaves the index in place, so a weight or client change does not reindex and does not pull. When a message does not say whether it is a new strategy or an edit, Melody asks before creating an index.
