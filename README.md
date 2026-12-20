# i20-site

i20.co.uk: plain-English analysis of UK jobs, pay, prices and health, published
the morning the Office for National Statistics releases each new figure.

`update_data.py` runs every weekday from GitHub Actions. For 11 topics, each tied
to one ONS series, it writes a new article only when ONS has published a newer
period than the last article. Every number in an AI draft is checked against the
ONS figures before it is published. Articles get permanent pages under
`insights/`; the archive lives in `_pipeline/articles.json` (not served).

Run `python update_data.py --rebuild` (or the workflow with "rebuild" ticked) to
regenerate all pages from the archive after changing a template.
