"""Curated evergreen artist list for setlist.fm "live staple" sources.

Editorial choice (owner request 2026-12-11): evergreen greats rather than current charts.
Two lists are merged and de-duplicated:

* ``rolling-stone``: Rolling Stone's "100 Greatest Artists of All Time" (2011 edition).
  Phil Spector (producer, not a touring act) is left out.
* ``best-selling``: the first 100 acts of Wikipedia's "List of best-selling music artists"
  (read 2026-12-11). R. Kelly is left out on editorial grounds.

Each entry is ``(name, type, country)``. ``type`` ("Person"/"Group") and ``country`` (ISO
code, ``None`` when the act spans several countries) only narrow the MusicBrainz lookup
for names shared by many acts, such as "Queen" or "Chicago". MusicBrainz IDs are resolved
in production, where the API is reachable, and never guessed.
"""

from __future__ import annotations

P, G = "Person", "Group"

ROLLING_STONE_GREATEST = (
    ("The Beatles", G, "GB"), ("Bob Dylan", P, "US"), ("Elvis Presley", P, "US"),
    ("The Rolling Stones", G, "GB"), ("Chuck Berry", P, "US"), ("Jimi Hendrix", P, "US"),
    ("James Brown", P, "US"), ("Little Richard", P, "US"), ("Aretha Franklin", P, "US"),
    ("Ray Charles", P, "US"), ("Bob Marley", P, "JM"), ("The Beach Boys", G, "US"),
    ("Buddy Holly", P, "US"), ("Led Zeppelin", G, "GB"), ("Stevie Wonder", P, "US"),
    ("Sam Cooke", P, "US"), ("Muddy Waters", P, "US"), ("Marvin Gaye", P, "US"),
    ("The Velvet Underground", G, "US"), ("Bo Diddley", P, "US"), ("Otis Redding", P, "US"),
    ("U2", G, "IE"), ("Bruce Springsteen", P, "US"), ("Jerry Lee Lewis", P, "US"),
    ("Fats Domino", P, "US"), ("Ramones", G, "US"), ("Prince", P, "US"),
    ("The Clash", G, "GB"), ("The Who", G, "GB"), ("Nirvana", G, "US"),
    ("Johnny Cash", P, "US"), ("The Miracles", G, "US"), ("The Everly Brothers", G, "US"),
    ("Neil Young", P, "CA"), ("Michael Jackson", P, "US"), ("Madonna", P, "US"),
    ("Roy Orbison", P, "US"), ("John Lennon", P, "GB"), ("David Bowie", P, "GB"),
    ("Simon & Garfunkel", G, "US"), ("The Doors", G, "US"), ("Van Morrison", P, "GB"),
    ("Sly & the Family Stone", G, "US"), ("Public Enemy", G, "US"), ("The Byrds", G, "US"),
    ("Janis Joplin", P, "US"), ("Patti Smith", P, "US"), ("Run-DMC", G, "US"),
    ("Elton John", P, "GB"), ("The Band", G, "CA"), ("Pink Floyd", G, "GB"),
    ("Queen", G, "GB"), ("The Allman Brothers Band", G, "US"), ("Howlin' Wolf", P, "US"),
    ("Eric Clapton", P, "GB"), ("Dr. Dre", P, "US"), ("Grateful Dead", G, "US"),
    ("Parliament", G, "US"), ("Aerosmith", G, "US"), ("Sex Pistols", G, "GB"),
    ("Metallica", G, "US"), ("Joni Mitchell", P, "CA"), ("Tina Turner", P, "US"),
    ("The Kinks", G, "GB"), ("Al Green", P, "US"), ("Cream", G, "GB"),
    ("The Temptations", G, "US"), ("Jackie Wilson", P, "US"), ("The Police", G, "GB"),
    ("Frank Zappa", P, "US"), ("AC/DC", G, "AU"), ("Radiohead", G, "GB"),
    ("Hank Williams", P, "US"), ("Eagles", G, "US"), ("The Shirelles", G, "US"),
    ("Beastie Boys", G, "US"), ("The Stooges", G, "US"), ("Four Tops", G, "US"),
    ("Elvis Costello", P, "GB"), ("The Drifters", G, "US"),
    ("Creedence Clearwater Revival", G, "US"), ("Eminem", P, "US"), ("James Taylor", P, "US"),
    ("Black Sabbath", G, "GB"), ("2Pac", P, "US"), ("Gram Parsons", P, "US"),
    ("JAY-Z", P, "US"), ("The Yardbirds", G, "GB"), ("Santana", G, "US"),
    ("Tom Petty", P, "US"), ("Guns N' Roses", G, "US"), ("Booker T. & the M.G.'s", G, "US"),
    ("Nine Inch Nails", G, "US"), ("Lynyrd Skynyrd", G, "US"), ("The Supremes", G, "US"),
    ("R.E.M.", G, "US"), ("Curtis Mayfield", P, "US"), ("Carl Perkins", P, "US"),
    ("Talking Heads", G, "US"),
)

BEST_SELLING_ARTISTS = (
    ("The Beatles", G, "GB"), ("Michael Jackson", P, "US"), ("Elvis Presley", P, "US"),
    ("Elton John", P, "GB"), ("Queen", G, "GB"), ("Madonna", P, "US"),
    ("Led Zeppelin", G, "GB"), ("Rihanna", P, "BB"), ("Pink Floyd", G, "GB"),
    ("Eminem", P, "US"), ("Mariah Carey", P, "US"), ("Whitney Houston", P, "US"),
    ("Taylor Swift", P, "US"), ("Beyoncé", P, "US"), ("Ed Sheeran", P, "GB"),
    ("AC/DC", G, "AU"), ("Eagles", G, "US"), ("Céline Dion", P, "CA"),
    ("The Rolling Stones", G, "GB"), ("Drake", P, "CA"), ("Garth Brooks", P, "US"),
    ("Kanye West", P, "US"), ("Coldplay", G, "GB"), ("Billy Joel", P, "US"),
    ("Justin Bieber", P, "CA"), ("Bruno Mars", P, "US"), ("Britney Spears", P, "US"),
    ("Metallica", G, "US"), ("Bruce Springsteen", P, "US"), ("U2", G, "IE"),
    ("Aerosmith", G, "US"), ("Phil Collins", P, "GB"), ("Barbra Streisand", P, "US"),
    ("ABBA", G, "SE"), ("Julio Iglesias", P, "ES"), ("Frank Sinatra", P, "US"),
    ("Katy Perry", P, "US"), ("Chris Brown", P, "US"), ("JAY-Z", P, "US"),
    ("Lady Gaga", P, "US"), ("Lil Wayne", P, "US"), ("Maroon 5", G, "US"),
    ("Adele", P, "GB"), ("Red Hot Chili Peppers", G, "US"), ("Bon Jovi", G, "US"),
    ("Fleetwood Mac", G, None), ("Rod Stewart", P, "GB"), ("Bee Gees", G, None),
    ("Roberto Carlos", P, "BR"), ("Nicki Minaj", P, "TT"), ("Linkin Park", G, "US"),
    ("George Strait", P, "US"), ("Journey", G, "US"), ("P!nk", P, "US"),
    ("Shania Twain", P, "CA"), ("Christina Aguilera", P, "US"), ("B'z", G, "JP"),
    ("Guns N' Roses", G, "US"), ("Backstreet Boys", G, "US"), ("Eric Clapton", P, "GB"),
    ("Neil Diamond", P, "US"), ("Prince", P, "US"), ("Paul McCartney", P, "GB"),
    ("Janet Jackson", P, "US"), ("Kenny Rogers", P, "US"), ("Santana", G, "US"),
    ("Simon & Garfunkel", G, "US"), ("The Doors", G, "US"), ("George Michael", P, "GB"),
    ("Dire Straits", G, "GB"), ("Foreigner", G, None), ("Chicago", G, "US"),
    ("Bob Dylan", P, "US"), ("Meat Loaf", P, "US"), ("Carpenters", G, "US"),
    ("Cher", P, "US"), ("Earth, Wind & Fire", G, "US"), ("David Bowie", P, "GB"),
    ("Def Leppard", G, "GB"), ("Stevie Wonder", P, "US"), ("Genesis", G, "GB"),
    ("Gloria Estefan", P, "US"), ("Tina Turner", P, "US"), ("James Taylor", P, "US"),
    ("Olivia Newton-John", P, None), ("Linda Ronstadt", P, "US"), ("The Beach Boys", G, "US"),
    ("Donna Summer", P, "US"), ("Diana Ross", P, "US"), ("The Supremes", G, "US"),
    ("Shakira", P, "CO"), ("Ariana Grande", P, "US"), ("Alicia Keys", P, "US"),
    ("Tim McGraw", P, "US"), ("Lionel Richie", P, "US"), ("Johnny Cash", P, "US"),
    ("Justin Timberlake", P, "US"), ("R.E.M.", G, "US"), ("Kelly Clarkson", P, "US"),
    ("Post Malone", P, "US"),
)


def curated_artists() -> list[dict[str, str | None]]:
    """Return both lists merged, in list order, de-duplicated by name."""
    seen: dict[str, dict[str, str | None]] = {}
    for list_name, rows in (("rolling-stone", ROLLING_STONE_GREATEST),
                            ("best-selling", BEST_SELLING_ARTISTS)):
        for name, artist_type, country in rows:
            entry = seen.get(name)
            if entry is None:
                seen[name] = {"name": name, "type": artist_type, "country": country,
                              "lists": list_name}
            elif list_name not in str(entry["lists"]):
                entry["lists"] = f"{entry['lists']},{list_name}"
    return list(seen.values())
