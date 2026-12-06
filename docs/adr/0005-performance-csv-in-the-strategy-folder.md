# A performance evaluation writes a CSV

Measuring a strategy writes `strategies/<id>/performance/<run>.csv` in the strategy library and commits it. The file has one row per query: category, nDCG, points, available gain, grade counts, and the rank of a relevant document. The evaluation still saves the average on the performance screen.
