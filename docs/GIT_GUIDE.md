# Git and GitHub guide for Aether

This guide covers publishing Aether, day-to-day git, and how to ship an update that users get from inside the app.

## 1. One-time setup

```bash
sudo pacman -S git github-cli
git config --global user.name  "Your Name"
git config --global user.email "you@example.com"      # use the email on your GitHub account
git config --global init.defaultBranch main
gh auth login                                          # choose GitHub.com → HTTPS → login with browser
```

## 2. Publish the project for the first time

1. **Put your username in the code.** Replace `your-github-username` everywhere:

   ```bash
   cd ~/aether
   grep -rl "your-github-username" . | xargs sed -i 's/your-github-username/YOURNAME/g'
   ```

   This changes `aether/__init__.py`, which the updater uses, plus the README, pyproject.toml and PKGBUILD.
   Also put your name in `LICENSE` and `pyproject.toml`.

2. **Create the repository and push:**

   ```bash
   git init
   git add .
   git commit -m "Aether 2.0.0"
   gh repo create aether --public --source=. --remote=origin --push \
       --description "Fast file manager for Linux with drive management and local semantic search"
   ```

3. **Create the first release.** This makes the in-app updater work:

   ```bash
   git tag -a v2.0.0 -m "Aether 2.0.0"
   git push origin v2.0.0
   ```

   The **Release** workflow (`.github/workflows/release.yml`) then:
   - checks that the tag matches `__version__`
   - builds `aether-2.0.0.tar.gz` and `SHA256SUMS`
   - creates the GitHub release, using the notes from `CHANGELOG.md`

   You can watch it under the **Actions** tab.

4. **Polish the repository page** (Settings and the ⚙ next to "About"):
   - Description, and the topics `file-manager`, `linux`, `arch-linux`, `pyqt6`, `qt`, `semantic-search`
   - Add a screenshot: take one, save it as `docs/screenshot.png`, then uncomment the line in README.md
   - Settings → General → Social preview: upload a 1280×640 image with the logo
   - Settings → Branches → add a rule for `main`: "Require status checks to pass" and select **CI**

## 3. Everyday git

| Task | Command |
|---|---|
| See what changed | `git status`, `git diff` |
| Save a snapshot | `git add -A && git commit -m "Add thumbnail size setting"` |
| Upload commits | `git push` |
| Download others' commits | `git pull` |
| History | `git log --oneline --graph` |
| Undo uncommitted changes to a file | `git restore path/to/file` |
| Unstage a file | `git restore --staged path/to/file` |
| Fix the last commit message (before pushing) | `git commit --amend` |
| Revert a pushed commit safely | `git revert <commit-id>` |

**Commit messages:** use a short imperative title, e.g. `Fix crash when ejecting card readers`, not `fixed stuff`.

### Branches: work on features without breaking main

```bash
git switch -c feature/tabs-pinning      # new branch
# ...edit, commit...
git push -u origin feature/tabs-pinning
gh pr create --fill                     # opens a pull request; CI runs the tests on it
gh pr merge --squash --delete-branch    # when it's green
git switch main && git pull
```

## 4. Releasing an update (what your users will receive)

1. Change the version in **`aether/__init__.py`**, for example `__version__ = "2.1.0"`.
   Use [Semantic Versioning](https://semver.org/):
   - `2.0.1` for bug fixes
   - `2.1.0` for new features
   - `3.0.0` for breaking changes
2. In **`CHANGELOG.md`**, move the items under *Unreleased* into a new section `## [2.1.0] - YYYY-MM-DD`.
3. Commit, tag and push:

   ```bash
   git add -A
   git commit -m "Release 2.1.0"
   git tag -a v2.1.0 -m "Aether 2.1.0"
   git push && git push origin v2.1.0
   ```

4. After a minute the release appears on GitHub. Everyone who installed with `install.sh` sees a banner,
   *"Aether 2.1.0 is available"*. They click **Update…**, then **Install Update**, then **Restart Now**.

If the release workflow fails because the tag and `__version__` differ, fix the version, then move the tag:
`git tag -d v2.1.0 && git push origin :refs/tags/v2.1.0`, then tag and push again.

## 5. Optional: publish on the AUR

`packaging/arch/PKGBUILD` is ready. Before you can publish:
- create an AUR account and add your SSH key
- update `pkgver` and `sha256sums` (`updpkgsums`), and `makepkg -si` to test

Then:

```bash
git clone ssh://aur@aur.archlinux.org/aether.git aur-aether
cp packaging/arch/PKGBUILD aur-aether/ && cd aur-aether
makepkg --printsrcinfo > .SRCINFO
git add PKGBUILD .SRCINFO && git commit -m "aether 2.0.0" && git push
```

Users can then run `yay -S aether`.
