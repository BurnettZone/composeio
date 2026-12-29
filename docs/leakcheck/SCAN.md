# The publication scan: what is read, what is refused, what is not read

`tools/publication_scan.py` (the scanning) and `tools/publication_read.py` (the reading) are shared code. They need
git and Python's standard library (3.12 or later) and nothing else, they name no project, and they hold no term.
Other projects copy the two files unchanged and call them with their own terms. In this repository
`tools/leakcheck.py` is the caller (`docs/leakcheck/PUBLISHING.md`).

    publication_scan.py --repo DIR --terms FILE [--terms FILE ...] --base REF --head REF [--net]
    publication_scan.py --repo DIR --terms FILE [--terms FILE ...] --tree REF
        [--exceptions FILE] [--report FILE] [--text FILE] [--held-paths-file NAME --held-paths-rule LABEL]
        [--allow-merge-committer "NAME <ADDRESS>"] [--note-path PATH] [--max-commits N] [--seconds N] [--end-with-stdin]

Exit 0 is a pass. Anything else is a refusal: the last line is `REFUSED: ` and one sentence, and the lines above it
name each place (never the matched text).

## The files a caller gives it

**The terms and the exceptions never come from the tree that is judged.** A change could bring its own exceptions file, or a
terms file that names nothing. Keep them outside the repository. A caller that has a default folder inside the repository
must refuse it when the revision under judgement tracks a path there (`tools/leakcheck.py` does this for `private/`).

**Terms files.** UTF-8, one rule a line, fields separated by a tab:

    pattern <TAB> control <TAB> why [<TAB> name]

`pattern` is a Python regular expression, matched without regard to case against one line at a time. `control` is a
text the pattern must match: a rule that misses its own control would never fire, so it is refused. `why` is for the
people who keep the file. Write letters with accents composed (NFC). `name` is what a finding prints (default `rule-<line number>`). Blank lines and lines that
start with `#` are not rules. A terms file that is missing, unreadable, not UTF-8, empty, or that holds a refused row
is a refusal, and so are two terms files with the same content. A refusal names the file by its position and the line,
never the pattern or the control. This is the format of the vocabulary and the denylist that
`tools/disclosure_guard.py` reads; over the same objects both give the same findings (a test pins it).

**Exceptions file** (optional; empty at the start). UTF-8, one a line: `path <TAB> blob id <TAB> reason`. The content
of exactly that object at exactly that path is not matched; its path still is. Each exception that is used is printed.
A file that changes has another id, so an exception never covers a later version.

## What is read

For a range: every commit reachable from the head and not from the base. For each one, against each of its parents
(the empty tree for a commit with none): every entry it adds or changes, as the path and the **whole new object**.
`--net` reads the difference between the merge base and the head as one step instead. `--tree` reads one tree whole.

- **No patch is parsed.** `git diff-tree -r -z --raw` names the entries, the whole listings of both trees
  (`git ls-tree -r -z`) must name the same ones, and `git cat-file --batch` gives each object by its id. Its size is
  asked separately (`--batch-check`); the bytes that arrive, and the bytes written, must have that size.
- **Every object is written into the work folder under a numbered name**, never its own, and is matched from there.
  The paths stand in a table, one a line, and are matched from that table. A finding names a path by its number.
- **Nothing takes the place of what stands there.** Each reading, form and join below is matched *beside* the text itself. The
  one exception is the random bytes of a proven signature (see the commit object).
- **The folders:** the names of folders stand in the paths of their files. An empty folder has none, so it is refused.
- **Text:** UTF-8, always (a byte that is not UTF-8 is a replacement mark there and hides nothing else); UTF-16 and UTF-32
  with a byte-order mark; latin-1 when the bytes are not UTF-8 as a whole. A file with a mark is also read without it. UTF-16
  without a mark is read when the whole file reads as such.
- **Content with a zero byte,** also: its runs of characters as latin-1, and as UTF-16 and UTF-32, little and big endian,
  at any offset (the letters below U+0600: Latin, Greek, Cyrillic, Armenian and Hebrew; and general punctuation).
- **Lines** end at LF, CR, CR LF, VT, FF, FS, GS, RS, U+0085, U+2028 and U+2029.
- **Other forms of a line:** NFC, NFKC, and the line without its invisible characters (zero-width and direction marks,
  soft hyphen, variation selectors), with the typesetter's hyphens (U+2010, U+2011) and apostrophes as a keyboard writes them.
- **A term that wraps:** each line is also matched joined with the next one by a space, as it is and with the comment
  and quote marks between the two removed. When the first line ends in a hyphen (`-`, U+2010, U+2011), a dot, a slash, an
  underscore, a soft hyphen or a zero-width space, the two are also joined without a space; after a hyphen also without the
  hyphen (`zorb-` / `lax` is read as `zorb-lax` and as `zorblax`). In a commit this is done inside the message and inside one
  header. It is done in every reading, also for the text inside a picture or a font.
- **Packed content,** with the standard library: zip (and the formats built on it), gzip, bzip2, xz, a zlib stream (or a bare
  deflate stream that could be a text by its bytes) that is the whole file, tar, WOFF (tables, metadata, private block), and the compressed text and colour profile of a PNG. What
  is unpacked is read like a file, and unpacked again, at most three levels deep and 200 MiB for one run. The names and
  comments inside a zip or a tar are read too. Several streams one after another are read as one text and each by itself.
- **Packed content that begins inside** a picture, a font, a sound or a text that is not UTF-8 (an icon's PNG, a font's gzip drawings, an
  archive behind a GIF): gzip, bzip2, xz, zlib (with the marks of a 32 KiB window, the usual ones) and PNG are read; a zip there,
  and the formats that are always refused, are refused. A zlib mark is two bytes and stands anywhere by chance, so what a zlib
  stream found by its mark holds is read as runs of characters (and looked into for packed content again), never as a file of
  its own kind: it is not refused for a zero byte. The same holds for the body of a PNG chunk of a kind that is not known.
- **A PNG** is read as text without the bodies of its pixel chunks (IDAT, fdAT): every other byte is read, the other chunks
  whole, the length, kind and checksum of every chunk, and any bytes after IEND (which are refused too).
- **A commit or a tag object, whole:** every header and the message, as UTF-8, as latin-1 too when the object is not UTF-8
  as a whole, and by each `encoding` header too (also that of a merged tag). When it holds a zero byte, its runs of UTF-16
  and UTF-32 too. The name and the address of a person are also matched as one line. Annotated tags in `refs/tags` that
  point into the range are read.
- **The text of a message or a tag is matched as it stands,** a `-----BEGIN ...-----` block in it as well. Only in the
  headers `gpgsig` and `gpgsig-sha256` are the base64 lines of a signature left out as letters and matched as the bytes
  that they hold, because random letters match a short rule by chance. The signature must be proven: full lines of one length,
  60 letters or more; the right checksum when OpenPGP gives one; and bytes that are OpenPGP signature packets, one SSH
  signature or one X.509 signed message from the first to the last. Everything else in those headers is matched both ways.
  Of a proven OpenPGP or SSH signature, the bytes are read as text except those that the structure proves to be random *at their
  exact length*: the signature value (its MPIs, or the fixed size of Ed25519 and Ed448), the two bytes of the hash prefix, the
  salt of a version 6 packet, and in a subpacket a time (4 bytes), a one-byte flag, a list of assigned algorithm numbers, an
  issuer key id (8 bytes), an issuer or intended-recipient fingerprint (a version byte and 20 or 32 bytes) and a digest of the
  size of its hash. A subpacket of any other kind (a notation, a user id, a policy URI, a key server, a key block with the user ids
  in it, a signature inside a signature, a kind that is not known, the attested certifications of kind 37 at any length), or of a
  known kind but not of its length, is read, as are bytes
  after the signature value, a signature value that does not parse exactly, and a version 3 packet unless it parses exactly. In an
  SSH signature the key is left out (its numbers only) when it is a plain public key of a known type that parses exactly, never a
  certificate (its key id and principals are read), and the signature blob when it parses exactly as one of a known algorithm.
  The fields that are read are matched one by one and joined, so that a term split over two of them is found. A signature that
  does not parse is read whole. The scan checks the length and the shape of a field, not that its bytes are random: a term as
  short as such a field, laid into one at its exact length, is not found.
  Some values have no fixed size, and are left out at whatever length their own encoding says: the numbers of an RSA, DSA or
  ECDSA OpenPGP signature value (any bit count that fits the packet), the value of an SSH `ssh-rsa` or `rsa-sha2-*` signature
  (any length), and the numbers of an `ssh-rsa` or `ssh-dss` public key (only the count of their parts is checked). Text that
  someone crafted into one of those is not found. Two values have a size that the scan checks: the two numbers of a legacy EdDSA
  OpenPGP signature value (the curve is Ed25519) are left out only when each is at most 32 bytes, and the value of an SSH
  `ecdsa-sha2-nistp256`, `-nistp384` or `-nistp521` signature only when r and s are each at most 33, 49 or 67 bytes; a longer
  one, and an ECDSA name of any other curve, is read whole.
- **Link targets** and the paths of submodules are read; a submodule's commit id is not a text.

## What is refused (never passed)

- packed content that cannot be unpacked to its end, is encrypted, is over the limit, or nests deeper than three levels;
- **bytes that belong to no part of it:** anything but zeros after the last gzip, bzip2 or xz stream, after a tar's end mark (or a
  tar without one), behind a tar's member, between or after the parts of a zip or a WOFF, after the end of a PNG;
- **an archive that disagrees with itself:** a zip member whose size, checksum, name or method is not what the zip's
  directory says; a tar header with a wrong checksum; a PNG chunk with a wrong length or checksum; a WOFF with a wrong size;
- a zip packed otherwise than stored, deflate, bzip2 or lzma; a sparse or multi-volume tar member, or a folder or link of a tar with content;
- a format known to hold packed text that the standard library cannot unpack: 7z, rar, zstd, lz4, WOFF2, PDF (also behind
  blank lines or other bytes, when `%PDF-` stands in the first KiB), compress (.Z), cab, ar, lzip, xar;
- content that is no text and whose format is not known: it holds a zero byte, or it is not UTF-8 and holds other control
  characters than those for blanks, lines and Escape. Known: PNG, JPEG, GIF, BMP, ICO, TIFF, RIFF (WebP, WAV, AVI), MP4 and MOV,
  Ogg, FLAC, MP3, TrueType and OpenType fonts, ICC colour profiles, AppleDouble (the `._name` files that a Mac puts into a zip
  or a tar), a tar's extended header (pax records, whose values may be bytes), and the packed formats above;
- a file in UTF-16 without a mark in which fewer than one character in four is ASCII (it is read, and it may be something else);
- an `encoding` header that names an encoding Python does not know, or one that is none for text (the object is still read);
- a commit that is not one (no tree, author or committer, a parent that is not a commit);
- a shallow or partial clone, a grafts file, an empty folder that the change adds, an entry named `.`, `..` or with an empty part (an
  absolute path);
- a list of held paths with a zero byte (it must be UTF-8 text);
- a git that does not answer in time, exits with an error, gives two answers, or gives fewer objects than it was asked for;
- a range with no commit, with fewer commits read than listed, or with more commits than the limit (200); a tree with no file.

Each refused file is named by its path's number. When there are findings too, both are printed.

## Held paths

With `--held-paths-file NAME` an added or changed path is a finding when a list names it: the list of the range's base, of the
commit, or of the parent it is read against. So a change that takes an entry out for a few commits gains nothing.

## What git is told

`GIT_NO_REPLACE_OBJECTS=1` and `--no-replace-objects`; no configuration of the machine or of the user; no `GIT_*`
variable of the caller; no lazy fetch. Nothing asks git for a difference of contents, so no textconv, external diff,
filter or `.gitattributes` of the change can alter what is read.

## What is not read

Pictures, sound and other formats:

- the pixels of a PNG: the bodies of its IDAT and fdAT chunks are neither read as text nor unpacked, so letters that stand in
  them (a stored deflate block) are not read either. In a PNG inside other content (an icon's) the pixel streams are not unpacked a
  second time; their bytes are read as part of that content;
- what the own compression of other pictures, sound, film and of a font's drawings holds (JPEG, GIF's and TIFF's LZW, ...):
  their bytes are read as runs of characters, and zlib streams in them are unpacked, but nothing else is decoded;
- a bare deflate stream, a damaged zlib stream, or one with another window size, **inside** a picture, a font, sound or film;
  and any other bytes hidden there that do not begin as one of the packed formats above does;
- a short zlib or deflate stream that is damaged or has more bytes after it, when it happens to hold no control character and does not
  begin with zlib's usual mark: no byte of it says what it is;
- packed content inside an archive's own small fields: the extra field or the comment of a zip or a gzip (they are read as they stand);
- UTF-16 or UTF-32 without a mark inside other content, in letters from U+0600 on (Arabic, the scripts of India, Chinese,
  Japanese, Korean), or of one single character; a file in UTF-32 without a mark is refused.

Text:

- text that is encoded again inside a text file: base64, quoted-printable, escapes, a minified or encrypted blob, packed data
  written in plain letters;
- letters outside ASCII in a file that is neither UTF-8, UTF-16, UTF-32 nor latin-1 (code page 1251, Shift-JIS, ...), and any
  letters in a file in EBCDIC or UTF-7. In a commit the `encoding` header says what it is, and it is read;
- a term that wraps over more than one line end, or over an empty line or an empty quote line;
- a term whose halves at the line end are parted by anything but blanks and the marks of comments, quotes, lists and strings: an
  opening bracket, markup such as `<br>`, a number of a list; a term that wraps *before* its hyphen, dot or slash;
- a wrap without a space from a line comment to a line that is none; after a dot also when a capital letter, a new list item or
  another kind of line follows, and an address that wraps at the dot before its at sign (its two halves are read). These joins would
  make a host or an address of two sentences. A new list item is a line that begins with `-`, `*` or `+` and a blank, or a number
  and a dot and a blank (also with `**` behind it); so the ` * ` lines of a block comment are not joined after a dot either;
- more than 400 characters on each side of a line end;
- a term with something inside it: markup, a colour code of a terminal, a control character, two blanks where the rule has one;
  letters of another script that only look the same;
- bytes of a proven signature that stand where its structure puts random bytes, at the exact length of their kind (the signature
  value, the hash prefix, a salt, a time, a flag, an issuer key id or fingerprint, an SSH key's numbers): see the commit object;
  a term that is as short as such a field and was laid in one is not found there;
- text crafted into a value that has no fixed size and is left out at the length it declares: the numbers of an RSA, DSA or
  ECDSA OpenPGP signature value, an SSH `ssh-rsa` or `rsa-sha2-*` signature value, the numbers of an `ssh-rsa` or `ssh-dss` key;
- the signature of a merged tag (`mergetag`), the signature of an annotated tag object, and an armor in a message body: they are
  read as text and never decoded, so base64 that spells a term inside them is not seen.

The repository:

- a tag of a tag: the inner tag's text. Tags, notes, and anything that is pushed or edited after the merge are no part of it;
- the digits of a commit's time and time zone; ids of objects that the change only points at;
- a file that the change does not touch;
- anything the terms do not name: this is a lexical tripwire over the terms somebody wrote down.

One regular expression on one very long line cannot be stopped from inside; the caller runs the scan as a process
with a time limit.
