# Changelog

Every release of OpsDeck, from its Conventional Commits. Install with `uv tool install git+https://github.com/lmtani/opsdeck@stable` and update with `uv tool upgrade opsdeck`; images are at `ghcr.io/lmtani/opsdeck`.

## 0.6.0 (2026-12-29)

### Features

- **github:** Add a wip view of each person's unmerged work ([aec2f34](https://github.com/lmtani/opsdeck/commit/aec2f34e792b0a0017156de826064809471a68df))
- **alerts:** Name the policies that did not fire, notify nobody or are off ([2e7d7fd](https://github.com/lmtani/opsdeck/commit/2e7d7fdd13a0fc2ef9da505a99d7bf06f054579e))
- **alerts:** List the muted policies and unmute them from there ([fd2ea6e](https://github.com/lmtani/opsdeck/commit/fd2ea6e1044fe07aa8d4d6da4fd430baac51b837))
- **alerts:** Follow the pointer with a time hairline across the lanes ([c58b407](https://github.com/lmtani/opsdeck/commit/c58b4074f830f9e40a3bd41db39d37517efcb2c3))
- **alerts:** Read an incident in a side panel, the timeline staying in sight ([24b38d8](https://github.com/lmtani/opsdeck/commit/24b38d8e6078cb641fd4e63abc36a938d26edeec))
- **alerts:** Light an incident's bar from its line and its line from its bar ([7565f6e](https://github.com/lmtani/opsdeck/commit/7565f6eccd5370530eedbf336539e1a0fca64fd1))
- **alerts:** Drag the divider to give the names more or less room ([5f1eedc](https://github.com/lmtani/opsdeck/commit/5f1eedce99584bf562fe9f92d0459601448438d9))
- **alerts:** Zoom into a stretch of the timeline by dragging over the axis ([459daa4](https://github.com/lmtani/opsdeck/commit/459daa4667ff8776f3d439b7a528cfb10ce69998))
- **alerts:** Arrange the board into sections and move rows by their handles ([508f568](https://github.com/lmtani/opsdeck/commit/508f56852f9afbe4583c205430a1cc35e122d994))

### Bug fixes

- **github:** Read open pull requests in small batches so GitHub does not time out ([affa4ae](https://github.com/lmtani/opsdeck/commit/affa4ae82d2f3996f064d50ee359e60d00892fe8))
- **github:** Correct wip stages and owners, and stop retrying when GitHub struggles ([dd24210](https://github.com/lmtani/opsdeck/commit/dd242103c04d40201543d51e05a319e9f430b70b))
- **alerts:** Draw a project's own lane as a density strip ([cc894af](https://github.com/lmtani/opsdeck/commit/cc894af3bebb1c61357513a707964311d289519e))
- **alerts:** Make a thin bar easier to hit ([ed606f9](https://github.com/lmtani/opsdeck/commit/ed606f985a9726b82e8242e0bd442ecf6bf6c36d))

### Documentation

- **readme:** Say what the alerts board lets you arrange ([852dd7e](https://github.com/lmtani/opsdeck/commit/852dd7ee7778820d06e82c195ce958a13e4cac33))
- Pin examples to 0.6.0 ([a96c263](https://github.com/lmtani/opsdeck/commit/a96c263eef588d519dc36474779ad4157d7c6fc8))

### Dependencies

- Bump the python group with 7 updates ([a371db8](https://github.com/lmtani/opsdeck/commit/a371db876e1e90361f49441ffbbe758451b28d4d))

## 0.5.0 (2026-12-17)

### Features

- **shield:** Show how each measure was judged and keep one incident from hiding the next ([60679a5](https://github.com/lmtani/opsdeck/commit/60679a53133c8b7ff81d03d6b8e166ce341c476d))
- **projects:** Give projects their own place, a switch per view and an access check ([f08e65e](https://github.com/lmtani/opsdeck/commit/f08e65e6f59c5910c8e8297a67e1086a3112f331))
- **shield:** Say who answered each request and judge senders one by one ([178e9f2](https://github.com/lmtani/opsdeck/commit/178e9f248a28ed32105457a0e50488369856b4f9))
- **shield:** Read each protection policy's rules and what its preview rules let through ([8a7f3b9](https://github.com/lmtani/opsdeck/commit/8a7f3b96b64eaa672003c39bd8065b34a3ab0ec4))
- **alerts:** Show what every project's alert policies say in one tab ([d1975cf](https://github.com/lmtani/opsdeck/commit/d1975cf31f1c1c0044d315029031aa416e77574c))
- **alerts:** Show how the policy behind an incident is set ([ddb287f](https://github.com/lmtani/opsdeck/commit/ddb287f392a27383a30b78d5cda7e05de6eacc17))
- **alerts:** Say who created a policy and who changed it last ([f40f76b](https://github.com/lmtani/opsdeck/commit/f40f76ba68f3458f529f5f9f54a3aa6253ac80b7))

### Bug fixes

- **projects:** Keep a project with its logs off consistent everywhere ([6808604](https://github.com/lmtani/opsdeck/commit/6808604f0aede4ac2c4b88761d640a4c03cc423f))
- **alerts:** Keep readings, details and notifications true to what was read ([0048767](https://github.com/lmtani/opsdeck/commit/004876787bd52214b38d56d3148912fa97494df9))

### Documentation

- Pin examples to 0.5.0 ([33409c8](https://github.com/lmtani/opsdeck/commit/33409c869bfb1c016df2ddfdb5030d995007561f))

### Maintenance

- Run the macOS package check by hand instead of on every pull request ([4debb8e](https://github.com/lmtani/opsdeck/commit/4debb8ea4e4281b6d69719c53532cf1e7b7891c9))

### Dependencies

- Bump astral-sh/setup-uv ([3f84c94](https://github.com/lmtani/opsdeck/commit/3f84c949266211d03ac492139941695b6054d209))
- Bump the python group with 3 updates ([96b14b2](https://github.com/lmtani/opsdeck/commit/96b14b2839633c3fbc92eff4bc8486f868c5cfb8))

## 0.4.0 (2026-12-08)

### Features

- **logs:** Scroll the sidebar and the entries on their own ([6a165c0](https://github.com/lmtani/opsdeck/commit/6a165c0256988d25055793af5d996dcdbf73c630))
- **shield:** Add the shield domain and its rules ([3e576bb](https://github.com/lmtani/opsdeck/commit/3e576bb39f0863703c1fd4aeccbef3f90091e0dc))
- **shield:** Read Google Cloud's metrics, logs and service settings ([ea49953](https://github.com/lmtani/opsdeck/commit/ea49953a71170260596dec7f5563da3f378b55e9))
- **shield:** Add the use case, its interval setting and the API ([84e75f1](https://github.com/lmtani/opsdeck/commit/84e75f144e639911c98af80ade433170d00ad30d))
- **shield:** Add the Shield tab ([47d6781](https://github.com/lmtani/opsdeck/commit/47d67815f28bff47304c070e4ecc1d0e74c182f0))
- **shield:** Read the routes, the database doors and what is behind a surface's requests ([7b24e59](https://github.com/lmtani/opsdeck/commit/7b24e59ce612331078072ff52eb205508e3988ab))
- **shield:** Show the ways in, the database doors and what is behind a signal ([01fbe42](https://github.com/lmtani/opsdeck/commit/01fbe425ba5ad60a96ae2ffd4250a54242cb8103))
- **shield:** Draw a project's ways in as a map ([ad3d984](https://github.com/lmtani/opsdeck/commit/ad3d984645fd15b9745eb75f60b1b3ea03aef887))
- **shield:** Keep a baseline of each door and route and tell what lets more in ([f3ea43a](https://github.com/lmtani/opsdeck/commit/f3ea43a292d1c8bd5729c4f222a1172bd90657e1))
- **shield:** Show what lets more in than accepted, with an accept button ([337510f](https://github.com/lmtani/opsdeck/commit/337510f51bcf7c2ba523237714d259a95f565c45))
- **shield:** Read every Cloud Storage bucket as a door ([8fefeb7](https://github.com/lmtani/opsdeck/commit/8fefeb7732d51ede4408efb06457692684a73a2a))
- **shield:** Show the buckets in a storage layer ([61802bf](https://github.com/lmtani/opsdeck/commit/61802bfdffb12ddc5c8b8c9be26f32a6197f97bd))
- **shield:** Read who reads the buckets and tell a new reader ([3e9adbd](https://github.com/lmtani/opsdeck/commit/3e9adbd9420e1157e4f6df0f6a55fa596e0f93e8))
- **shield:** Show who reads the buckets in a readers layer ([38c0a00](https://github.com/lmtani/opsdeck/commit/38c0a001a5e36adf432768c4321c129752bc77ef))
- **shield:** Link each signal to the logs of its stretch ([47f7a14](https://github.com/lmtani/opsdeck/commit/47f7a14f2c1cb555047abb4306909bb54e1d7c3e))

### Bug fixes

- **docker:** Reinstall the package on every image build ([d4beeea](https://github.com/lmtani/opsdeck/commit/d4beeea49549ca327a162135f6f6ef72766dec25))
- **shield:** Keep the query in the Logs Explorer links the page builds ([ada02e4](https://github.com/lmtani/opsdeck/commit/ada02e4b7c1ae944d07dca4623cb23c2bb969563))
- **shield:** Give the senders' log links the span of their reading ([53b67a4](https://github.com/lmtani/opsdeck/commit/53b67a4983a224999703f70f30732b901f64aadd))

### Refactoring

- **logs:** Share the entry reader and the credentials messages ([a123b4e](https://github.com/lmtani/opsdeck/commit/a123b4eda2a4dfcc6c770a023a9ac39bc4aea350))

### Documentation

- **shield:** Describe the Shield tab and the roles it needs ([09b71a8](https://github.com/lmtani/opsdeck/commit/09b71a8a0d236ad8da3c38d30061c02367218ddf))
- **shield:** Describe the routes, the database doors and the look into block ([5eaf8ec](https://github.com/lmtani/opsdeck/commit/5eaf8ec0fcc86d26d470d5f133c56d056f65f9c6))
- **shield:** Describe the map of the ways in ([482b087](https://github.com/lmtani/opsdeck/commit/482b08775c124a83961c67f0b6f68b982aede80e))
- **shield:** Describe the exposure changes ([06cbbff](https://github.com/lmtani/opsdeck/commit/06cbbffdf89deaaa422d55793976c29cd4abec9c))
- **shield:** Describe the Cloud Storage buckets ([fe530f3](https://github.com/lmtani/opsdeck/commit/fe530f31b9a30de24646ea852c11c7b708c8c44e))
- **shield:** Describe who reads the buckets ([8235975](https://github.com/lmtani/opsdeck/commit/8235975ccaa82be44901d988e383cf398cdf6440))
- **shield:** Describe the links to a signal's evidence ([377dd44](https://github.com/lmtani/opsdeck/commit/377dd444946be56798b60c5883af68c8c6af7338))
- Pin examples to 0.4.0 ([10d3673](https://github.com/lmtani/opsdeck/commit/10d36730c7d57c2c1a7206322f4cdcaa05d07524))

### Dependencies

- Bump docker/login-action ([44049cf](https://github.com/lmtani/opsdeck/commit/44049cfe3af3a4135466a9be924d6f880a4113ec))
- Bump the python group across 1 directory with 7 updates ([689275f](https://github.com/lmtani/opsdeck/commit/689275f0185280abbfe3d3ebc9bb40af102caf2c))
- Upgrade filelock to 4.3.3 ([fcf4111](https://github.com/lmtani/opsdeck/commit/fcf4111b3878b51041094046adcc576937da2547))
- Bump astral-sh/setup-uv ([1dd0884](https://github.com/lmtani/opsdeck/commit/1dd0884fd161ba516b9439ef3efced4b9a3013c7))
- Bump the python group across 1 directory with 11 updates ([db6bcc4](https://github.com/lmtani/opsdeck/commit/db6bcc4526f21cb62fc0d7ce99ddf90dbf404f09))

## 0.3.0 (2026-11-03)

### Features

- **cli:** Start OpsDeck at login with `opsdeck service install` ([dab7d35](https://github.com/lmtani/opsdeck/commit/dab7d35e8fe733ba3ab36d59a2c5c8c011c605c8))
- **logs:** Desktop notifications for watched filters ([97129f9](https://github.com/lmtani/opsdeck/commit/97129f96a170ce0e04abd4e460b6d5c903c0324f))
- **logs:** Watch and notify from one button ([c9c596d](https://github.com/lmtani/opsdeck/commit/c9c596d077227875d478e56933a4b1624e907d21))
- **logs:** Mark Cloud Run and App Engine deploys over the results ([903b48e](https://github.com/lmtani/opsdeck/commit/903b48ec463489ffe01815ca8e982505ede9b976))
- **logs:** Show that deploy markers are loading ([17d27ff](https://github.com/lmtani/opsdeck/commit/17d27ff8fc6eb9ea1c5f01053dc44a7c5ee4758e))
- **logs:** Check that a log source can be read before saving it ([b4cd136](https://github.com/lmtani/opsdeck/commit/b4cd136cc7c37b5bd85fc4267f1112fa3c0dd3d6))

### Bug fixes

- **cli:** Show each launchd status field once ([18ee805](https://github.com/lmtani/opsdeck/commit/18ee8053b3adc514cb2a601c9ae7e282b8ee74c2))

### Documentation

- **readme:** Mark the service optional and split install into update and uninstall ([52c10d2](https://github.com/lmtani/opsdeck/commit/52c10d22f3c6638a627c4df750784b36b07869aa))
- Note the deploy markers' loading state in the architecture notes ([580d670](https://github.com/lmtani/opsdeck/commit/580d6703247111ab371a518c62fc5afdb902ebc1))
- Pin examples to 0.3.0 ([ad3b072](https://github.com/lmtani/opsdeck/commit/ad3b07297311e8f2f8207c5b1dc147496e31347b))

### Dependencies

- Bump the python group with 2 updates ([8b2a67f](https://github.com/lmtani/opsdeck/commit/8b2a67f176197cbeeb3aed46c45804d1d1df8bfe))

## 0.2.0 (2026-11-01)

### Features

- OpsDeck, a personal devops dashboard ([5155685](https://github.com/lmtani/opsdeck/commit/51556854d3a18a97aa866413725a8854b5bcda51))
- English UI, API messages and event wording ([9ff77e4](https://github.com/lmtani/opsdeck/commit/9ff77e4099efdb96d08f2932d790ed72774f395f))
- Build the image for arm64 as well as amd64 ([027b396](https://github.com/lmtani/opsdeck/commit/027b3962349b15e75e94bbbc7663c69855e1b980))
- Explain why a GitHub token does not work ([764ebed](https://github.com/lmtani/opsdeck/commit/764ebed448217f2fe05ce92cec672d7c41db7241))
- **github:** Desktop notifications for new feed events ([ee1ebfc](https://github.com/lmtani/opsdeck/commit/ee1ebfc645ae15130d31494cc440555301ae2919))
- **github:** Live switch to pause background updates ([9cf51f9](https://github.com/lmtani/opsdeck/commit/9cf51f92901791fea42acc992d1b4a300ae3c348))
- **github:** Confirm with a notification when a feed's bell is turned on ([062fbe2](https://github.com/lmtani/opsdeck/commit/062fbe243f2c83fc4d6bd1620ed0c8cd0dff1c14))
- **github:** Per-day contributors strip under the histogram ([30d5119](https://github.com/lmtani/opsdeck/commit/30d5119fbb2d550eb9ab2e59ccfab33f2ed59312))
- **github:** Side panel with the full context of an event ([4dc8a9b](https://github.com/lmtani/opsdeck/commit/4dc8a9bc54c66b6304f3eeaa0a0284cd829fde44))
- **github:** Conversation and pull request stats in the event panel ([6605abb](https://github.com/lmtani/opsdeck/commit/6605abbb57cb3762a4948d40a369c128b4688ddf))
- **web:** Installable PWA with offline notice and app badge ([b754a1a](https://github.com/lmtani/opsdeck/commit/b754a1a6ba89ca7aab17f3ddaf86d26f48e54775))
- **github:** Daily contributions per person from repository history ([592932e](https://github.com/lmtani/opsdeck/commit/592932e7b8fe6049d7f2cc8bb744bd11a6930dc8))
- **web:** Contributors mode in the GitHub tab ([aa76a65](https://github.com/lmtani/opsdeck/commit/aa76a65677f559fa0a95ff187e3a5a502b51e459))
- **github:** List what a person did on a contributors day ([4f35817](https://github.com/lmtani/opsdeck/commit/4f358172fd94665e96a5566204c339d0bf8a5460))
- **github:** Count a person's reviews of a pull request once per day ([c12c98a](https://github.com/lmtani/opsdeck/commit/c12c98a351281b2730a93ac7abb8c77ca91d8d5c))
- **web:** Clearer loading and arriving events in the GitHub tab ([385f66c](https://github.com/lmtani/opsdeck/commit/385f66c3d72be31ecdd40781522e46353ff0d040))
- **web:** Network mode in the GitHub tab ([9c4ed33](https://github.com/lmtani/opsdeck/commit/9c4ed3310f8ffdd32671cee04a07e1f32fdaf8df))
- **share:** Export and import cards, filters and feeds ([887a7d8](https://github.com/lmtani/opsdeck/commit/887a7d825ef88fd3b7891658b5f65a0d46c9dcf4))
- **web:** Export and import from the links, logs and GitHub views ([6eaccaf](https://github.com/lmtani/opsdeck/commit/6eaccaf1ea6af50827ade28c21ee01837c13e110))
- **web:** Severity histogram over the log results ([55fe28f](https://github.com/lmtani/opsdeck/commit/55fe28f4b9d72f73fb8c6d846aa962583fac8b39))
- **logs:** Log sources, with refinements written by the provider ([a6354c3](https://github.com/lmtani/opsdeck/commit/a6354c396fe739e1ffc1fdb2542f49fcfbdce6a2))
- **web:** Order the tabs GitHub, Logs, Links ([efdd243](https://github.com/lmtani/opsdeck/commit/efdd2430749839136b39fab4f71485e4848dcf85))
- **logs:** Watched filters count new entries in the background ([1d96316](https://github.com/lmtani/opsdeck/commit/1d963168cab4fbbb818eb880b07492e46a3553a7))
- **logs:** Show the new entries of a watched filter, whatever its window ([aade6e1](https://github.com/lmtani/opsdeck/commit/aade6e1f47060b0dc7976540b54eaead771a917b))
- **web:** Show when the next background update runs ([a837cf7](https://github.com/lmtani/opsdeck/commit/a837cf78bc28cbab180463a25c7238357e20a0b7))
- **settings:** Let the user choose how often background updates run ([81a9bb2](https://github.com/lmtani/opsdeck/commit/81a9bb2b88f68a409bdcc0cc9ab1bd0afcc9368a))
- **web:** Reopen the last tab on reload ([6e562d2](https://github.com/lmtani/opsdeck/commit/6e562d2cd262ca9a788f30ab50a51bcb7b03ca7f))
- Back up everything to one file and restore it ([f50eb0a](https://github.com/lmtani/opsdeck/commit/f50eb0aa773c9ec68f6e026748be397544b64b39))
- Install OpsDeck with `uv tool install` and keep its data in the user's data directory ([08f657c](https://github.com/lmtani/opsdeck/commit/08f657cebe0f03543fbf8f356d49575a18f9df4c))
- Release workflow and an in-app notice of new releases ([be75ff3](https://github.com/lmtani/opsdeck/commit/be75ff31dc1f0400e2f894c6441c87cc5e05360f))
- **release:** Release notes and changelog written by git-cliff from the Conventional Commits ([a133a6b](https://github.com/lmtani/opsdeck/commit/a133a6b7710eda96ce52f420d6fd8214ea8df627))
- **release:** A stable branch that follows releases, for uv tool upgrade ([2910fff](https://github.com/lmtani/opsdeck/commit/2910fff0833779411400a6e81645fd81ecc07865))
- **links:** Remove command cards (**breaking**) ([5d03815](https://github.com/lmtani/opsdeck/commit/5d038154de731060c505599d3dac9b17cfa83670))

### Bug fixes

- Logs tab works in Docker and explains its errors ([206ef6c](https://github.com/lmtani/opsdeck/commit/206ef6c682388b0919ba7c2518ec588bab634eaa))
- **web:** Tray icons for export and import instead of bare arrows ([7e97f82](https://github.com/lmtani/opsdeck/commit/7e97f820244c74047e156077d1e6ed55a7373353))
- **web:** Align icon-only card buttons with the others ([a2dd506](https://github.com/lmtani/opsdeck/commit/a2dd506e49350c941b1b3f8df21691d8cd46938c))
- **web:** Keep the countdown line where it was after switching tabs ([0c9a709](https://github.com/lmtani/opsdeck/commit/0c9a7093e4b8af3c6469d18d6dd2e5fb25cdebd6))

### Performance

- **github:** Refresh event windows incrementally ([c43f6b1](https://github.com/lmtani/opsdeck/commit/c43f6b1f530e0e7d65ac3cb5bb9b5f5d228ae303))

### Refactoring

- **web:** Move the floating tooltip into a shared module ([c2a3503](https://github.com/lmtani/opsdeck/commit/c2a3503493d5758fb78bdec93b063a2ba350fb87))
- **logs:** Read logs through the Cloud Logging API only ([7392a77](https://github.com/lmtani/opsdeck/commit/7392a774c470c54eb631c6a6d3425ca9c63f75fe))
- **infrastructure:** One subpackage per outside system ([0046dda](https://github.com/lmtani/opsdeck/commit/0046dda9262d74fdc5f6edff3682eb3c31b93398))
- **github:** Split the provider into one reader per view ([2e2b665](https://github.com/lmtani/opsdeck/commit/2e2b66539f9a6d0acc905400308982694cf9c197))
- **persistence:** One SQL adapter for SQLite and MySQL ([c257df2](https://github.com/lmtani/opsdeck/commit/c257df2e85b4d825ac398a92e1a9938e09fc3303))

### Documentation

- Clearer setup for the GitHub and Logs tabs ([e0ba7b6](https://github.com/lmtani/opsdeck/commit/e0ba7b695465b7a40ff67691fc81cbd3b43b5528))
- Describe config sharing in CLAUDE.md ([35a9528](https://github.com/lmtani/opsdeck/commit/35a9528eda0058024d3c928bc8fbb299527600e8))
- Shorten the README to setup and move the feature tour to docs/ ([8cdcafe](https://github.com/lmtani/opsdeck/commit/8cdcafe5045c7294059dc6943d4ac5a29084bacf))
- Install notes for macOS ([e3d846f](https://github.com/lmtani/opsdeck/commit/e3d846f2d6821f20fbfa45c6447d81f434dcb7ea))

### Maintenance

- English docs, Docker Compose setup, no private infra ([b4fd701](https://github.com/lmtani/opsdeck/commit/b4fd701036014b2dbd4b4c7ec1ba3a3bb67be82e))
- Pre-commit hooks with ruff, mypy, Biome and gitleaks ([f1c6a87](https://github.com/lmtani/opsdeck/commit/f1c6a87177fec75502048698b5f56f9ec1c7e2b1))
- **security:** Audit dependencies and workflows, fix what they found ([dcbc637](https://github.com/lmtani/opsdeck/commit/dcbc6371b1fb42343bea8879e8f344aff045bc96))
- Install and serve the package on Apple silicon macOS too ([5565f26](https://github.com/lmtani/opsdeck/commit/5565f260be5b83ddd836859e3dadfc449af0c88d))

### Dependencies

- Bump the actions group with 6 updates ([49aa6f5](https://github.com/lmtani/opsdeck/commit/49aa6f50015a0f7ca10cf310c31e83b27e72220e))
- Bump the python group with 6 updates ([915bd49](https://github.com/lmtani/opsdeck/commit/915bd492af63027f4620f4c1ac4271a63133c8b1))
