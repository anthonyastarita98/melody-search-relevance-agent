# The strategy library is the search API

Each strategy lives in its own folder in a repository separate from search-api and search-ui. The folder is the API a customer copies: `api.py` prepares the shopper text and returns the Elasticsearch body, and a README explains the strategy. Melody pulls that repository when it measures, then runs the query categories through the same functions. A fresh server per evaluation would not change the score. Adding, renaming, or deleting a strategy commits that folder.
