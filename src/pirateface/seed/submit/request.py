from pirateface._internal.key import env_key
from pirateface.client import api
from pirateface.config import API
from pirateface.seed import user
from pirateface.seed.user import SeedError


def confirm_terms(repo, lic, paths, out):
    """Ask for the submission terms and say what accepting them means. Must run before seeding starts:
    a torrent shared to the swarm that is never submitted is pointless noise for the peers."""
    print(f"""
==> Submitting {repo} ({lic}, {len(paths)} files) to {API}. By typing yes you confirm:
    1. You have the complete files and the right to redistribute them.
    2. The repository, revision, license, checksums and evidence are accurate, and
       the files are not malware, mislabeled or tampered with. You take responsibility.
    3. Pirate Face may review, reject or remove it and respond to takedowns.
    4. BitTorrent shows your IP to peers, and the torrent has no secrets or personal info.
    5. You agree to the Terms ({API}/terms#model-torrent-submissions) and Listing policy ({API}/policy).""")
    if not user.YES and user.ask("    Type yes: ") != "yes":
        raise SeedError(f"not submitted. Your torrent is in {out}; rerun any time")


def confirm_and_post(repo, src, key, body, lic, paths, out, torrent_path, proof=None):
    """POST and say what the answer means. proof() answers the site's block challenge once the terms are
    accepted: the .torrent goes to the site only after yes."""
    if proof:
        body |= proof()

    code, answer = api.submit(key, body)
    result = answer.get("status") or answer.get("error") or answer
    print()
    if code == 200 and result == "approved":
        print(f"Listed! {API}/{repo}")
    elif code == 200 and result == "pending":
        print(f"Submitted. The repo is not on Hugging Face, so it's in the review queue: {API}/{repo} once approved.")
    elif code == 409:
        print(answer.get("error") or "Already submitted.")
        if answer.get("existing", {}).get("magnet"):
            # The torrent just added is not listed: the listed one has these files.
            print(f"Remove {torrent_path.name} from your torrent client; Pirate Face does not list it.")
            print(f"Then run `pf seed {repo} {src}` to seed the listed torrent with these files.")
            return
    elif code == 401:
        if not env_key():
            user.KEY_FILE.unlink(missing_ok=True)  # an env-var key may not be the one saved on disk
        raise SeedError(f"key rejected. Get a new one at {API}/settings and rerun")
    elif code == 429:
        raise user.RateLimited(str(result))
    else:
        raise SeedError(f"HTTP {code}: {result}")
    print(f"Keep seeding. Your files: {out}")
