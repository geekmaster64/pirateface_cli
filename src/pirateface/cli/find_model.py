def register(sub):
    f = sub.add_parser(
        "find-model",
        help="what listed model does this local file belong to (sha256)",
        description="Hash a local file and print every listed model whose sha256 it matches, via the site's "
        "/api/files/by-sha256 lookup. Only files the site lists (and that are at least 1 MiB) can match.",
    )
    f.add_argument("file", help="the local file to identify")


def run(args):
    from pirateface.find import model

    return model.find(args.file)
