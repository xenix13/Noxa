"""IMDb ratings, from the public dataset IMDb publishes every day (title.ratings.tsv.gz, about 8 MB, no key).

The file is read as it downloads and only the ratings of titles in the libraries are kept."""
import gzip
import io
import os
import urllib.request

from . import __version__

RATINGS_URL = os.environ.get("NOXA_IMDB_RATINGS", "https://datasets.imdbws.com/title.ratings.tsv.gz")


def title_url(imdb_id):
    return f"https://www.imdb.com/title/{imdb_id}/" if imdb_id else None


def refresh(ctx, job=None):
    """-> number of titles whose rating was updated (None: no title with an IMDb id)."""
    db = ctx.db
    wanted = {r["imdb_id"] for r in db.all("SELECT DISTINCT imdb_id FROM items WHERE imdb_id LIKE 'tt%' "
                                           "AND type IN ('movie','show','episode')")}
    db.release()
    if not wanted:
        return None
    found = {}
    req = urllib.request.Request(RATINGS_URL, headers={"User-Agent": f"Noxa/{__version__}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        with gzip.GzipFile(fileobj=r) as gz:
            for n, line in enumerate(io.TextIOWrapper(gz, encoding="utf-8", errors="replace")):
                if job and n % 200000 == 0:
                    job.check()
                    job.progress = min(0.95, n / 1600000)  # (about 1.6 million lines)
                tconst, _, rest = line.partition("\t")
                if tconst in wanted:
                    rating, _, votes = rest.rstrip("\n").partition("\t")
                    try:
                        found[tconst] = (float(rating), int(votes))
                    except ValueError:
                        pass
    with db.tx():
        db.run("UPDATE items SET imdb_rating=NULL, imdb_votes=NULL WHERE imdb_rating IS NOT NULL")
        for tconst, (rating, votes) in found.items():
            db.run("UPDATE items SET imdb_rating=?, imdb_votes=? WHERE imdb_id=?", (rating, votes, tconst))
    return len(found)
