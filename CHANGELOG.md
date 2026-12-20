# Changelog

## [0.2.0](https://github.com/jslaw42/vante/compare/v0.1.0...v0.2.0) (2026-12-20)


### ⚠ BREAKING CHANGES

* a global config that still holds a [pricing] table fails to load until the table is removed.

### Features

* **agents:** add framework-free agent tools for graph and lead queries ([#102](https://github.com/jslaw42/vante/issues/102)) ([40a445c](https://github.com/jslaw42/vante/commit/40a445c8c11387aace7d12b0dbbe1d147b96432b))
* **agents:** add the lead agent with chat turns, report turns and the brief ([#117](https://github.com/jslaw42/vante/issues/117)) ([5cbd021](https://github.com/jslaw42/vante/commit/5cbd02169348737b6094c64a3a4a4ee5a8da5227))
* **agents:** add the specialist runtime, lead dispatcher and dev lead ([#116](https://github.com/jslaw42/vante/issues/116)) ([5cdc121](https://github.com/jslaw42/vante/commit/5cdc1218ac16fe5558eba7cd97759e9eaf106767))
* **blackboard:** propose leads for new entities and auto-approve passive leads ([#106](https://github.com/jslaw42/vante/issues/106)) ([3afde00](https://github.com/jslaw42/vante/commit/3afde00c33ff3a604904155ab9a2f1e0e5b78ad2))
* **cli:** add vante setup ([#103](https://github.com/jslaw42/vante/issues/103)) ([b33cbff](https://github.com/jslaw42/vante/commit/b33cbffa197a7fb8c32a1f88fff6b0bdb095f025))
* **doctor:** report disabled specialists when container runtime is unavailable ([#112](https://github.com/jslaw42/vante/issues/112)) ([e294147](https://github.com/jslaw42/vante/commit/e2941470089e23dd6f92b268f6520e586a63f23b))
* enforce investigation scope independently of auto-approval ([#153](https://github.com/jslaw42/vante/issues/153)) ([8a04233](https://github.com/jslaw42/vante/commit/8a04233d916acc237a7f2a3ef871b3dc522e98de))
* **lead:** let the lead agent propose evidence-backed claims in chat ([#156](https://github.com/jslaw42/vante/issues/156)) ([e88b656](https://github.com/jslaw42/vante/commit/e88b6565004457b957471274536c57d52a6ff74e))
* **llm:** enforce fail-closed llm.egress independent of adapter egress ([#93](https://github.com/jslaw42/vante/issues/93)) ([0c879b0](https://github.com/jslaw42/vante/commit/0c879b02b0921fad3674c8554d14759e7003f7a5))
* **pricing:** price model and adapter usage offline ([#98](https://github.com/jslaw42/vante/issues/98)) ([65de024](https://github.com/jslaw42/vante/commit/65de024b0ad86443fea7f2d25bf213be4bfb1519))
* **project:** add project lock, checkpoints.db checkpointer and running lead recovery ([#113](https://github.com/jslaw42/vante/issues/113)) ([903d784](https://github.com/jslaw42/vante/commit/903d784f77739569b9e0a8e90d1dcc21d97cc8f6))
* **redaction:** redact configured secrets before storage, logs and error output ([#99](https://github.com/jslaw42/vante/issues/99)) ([371879d](https://github.com/jslaw42/vante/commit/371879de9ab1a9289a71eeac5c03a8c03d19b37f))
* remove offline pricing and lead cost estimates ([#150](https://github.com/jslaw42/vante/issues/150)) ([88df05b](https://github.com/jslaw42/vante/commit/88df05b61c273b6d2a9c2550d962ec0035b1200c)), refs [#137](https://github.com/jslaw42/vante/issues/137)
* **session:** add /seed and deduplicate seeds across redirects ([#155](https://github.com/jslaw42/vante/issues/155)) ([97c2655](https://github.com/jslaw42/vante/commit/97c2655670bd3a86def0111e00b05e191291d6b8)), refs [#145](https://github.com/jslaw42/vante/issues/145)
* **session:** add vante open with the session and lead backlog commands ([#118](https://github.com/jslaw42/vante/issues/118)) ([6c3fb14](https://github.com/jslaw42/vante/commit/6c3fb1489e707cd6508bc67f0f16a1e2b47c34d1))
* **session:** announce new claims and count proposed claims in /status ([#158](https://github.com/jslaw42/vante/issues/158)) ([ec4d920](https://github.com/jslaw42/vante/commit/ec4d920846bf30d5dd67da269070cba67b44ccf6))
* **session:** ask before pulling missing adapter images ([#120](https://github.com/jslaw42/vante/issues/120)) ([a774ebc](https://github.com/jslaw42/vante/commit/a774ebc2fe55eaaff221976fa353d61217b1dd6b))
* **session:** chat with the lead agent, run report turns and resume ([#121](https://github.com/jslaw42/vante/issues/121)) ([8789ed4](https://github.com/jslaw42/vante/commit/8789ed486cfd5fac04e1cc3cc332dbb7a547a020))
* **session:** confirm and reject claims with an audited decision ([#157](https://github.com/jslaw42/vante/issues/157)) ([ccb9259](https://github.com/jslaw42/vante/commit/ccb9259de44345bcb65cdff5d7deba52e7eac458))
* **session:** keep input live and show progress during lead agent turns ([#131](https://github.com/jslaw42/vante/issues/131)) ([b5dc222](https://github.com/jslaw42/vante/commit/b5dc222bf1621ab0e45f6da57f737b16b99df7b3))
* **session:** open the transcript with an ASCII banner header ([#160](https://github.com/jslaw42/vante/issues/160)) ([0c93e23](https://github.com/jslaw42/vante/commit/0c93e238d388df83edd74d154277d1491f5b3e44))
* **session:** pin the input and session footer to the bottom of the terminal ([#128](https://github.com/jslaw42/vante/issues/128)) ([a64db54](https://github.com/jslaw42/vante/commit/a64db5484c25b196e9c177c36f8c4d9fc50c1b52))
* **session:** preview same_as merges and ask again before merging ([#159](https://github.com/jslaw42/vante/issues/159)) ([050c722](https://github.com/jslaw42/vante/commit/050c722fd69c6a70c406ea61ecb72142afb17caf))
* **session:** render Markdown replies and reports in a compact transcript ([#130](https://github.com/jslaw42/vante/issues/130)) ([f5075c7](https://github.com/jslaw42/vante/commit/f5075c72ba313554459387852bc85269e47f54a1))
* **session:** review project claims offline with /claims ([#154](https://github.com/jslaw42/vante/issues/154)) ([eeb4cc1](https://github.com/jslaw42/vante/commit/eeb4cc1b40213352e3cffe0952ccb22035cd1b15))
* **session:** show a lead's progress with /jobs &lt;lead-id&gt; ([#127](https://github.com/jslaw42/vante/issues/127)) ([4238513](https://github.com/jslaw42/vante/commit/4238513c447a62c7bc0d6bfcb53bf35d31c0453f))
* **session:** show cumulative token usage by role, model and lead ([#151](https://github.com/jslaw42/vante/issues/151)) ([426065d](https://github.com/jslaw42/vante/commit/426065d851370e808c7f9a5babe38bf7654a271f)), refs [#139](https://github.com/jslaw42/vante/issues/139)
* **session:** show live jobs and toggle the list with Ctrl-J ([#129](https://github.com/jslaw42/vante/issues/129)) ([a69740f](https://github.com/jslaw42/vante/commit/a69740f74f45e2f9d6efd1b3e8edc11600325ae9))
* **session:** show opt-in Anthropic thinking summaries by role ([#132](https://github.com/jslaw42/vante/issues/132)) ([514b0bc](https://github.com/jslaw42/vante/commit/514b0bc4c3246fe1e695a31daf139fbbae6f4620))
* **session:** start chat at the top and highlight the input ([#133](https://github.com/jslaw42/vante/issues/133)) ([4d14fff](https://github.com/jslaw42/vante/commit/4d14fff3da8d7262b7dae24caedeea9ec54c987e))
* **specialists:** add specialist definitions, infra-mapper and capabilities ([#83](https://github.com/jslaw42/vante/issues/83)) ([60499c7](https://github.com/jslaw42/vante/commit/60499c72a0651a722db1ff40a7928445b08e37f6))
* **store:** add leads, audit log, brief, usage and inv new --purpose ([#92](https://github.com/jslaw42/vante/issues/92)) ([7488bde](https://github.com/jslaw42/vante/commit/7488bde1346326a5649829ce8084f380fd2d4e45))
* **store:** persist claim origins and make proposals idempotent ([#152](https://github.com/jslaw42/vante/issues/152)) ([ad7ee70](https://github.com/jslaw42/vante/commit/ad7ee70365d8d855676a710f2e69b408554443fe))
* support OpenAI-compatible LLM endpoints ([#125](https://github.com/jslaw42/vante/issues/125)) ([535669c](https://github.com/jslaw42/vante/commit/535669ca1b7836ffcfc5aef910fe63e663b24990))
* **tools:** record per-platform image download sizes in images.lock ([#76](https://github.com/jslaw42/vante/issues/76)) ([ad6df52](https://github.com/jslaw42/vante/commit/ad6df523c767cbdd398cb0ac2147d97002465857))


### Bug Fixes

* **container:** finish proxied teardown on cancellation and isolate CLI process group ([#96](https://github.com/jslaw42/vante/issues/96)) ([58ae21d](https://github.com/jslaw42/vante/commit/58ae21d71b794df2c77e85ab7711ebfbc1e932f0))
* **container:** kill container CLI process group and close pipes on timeout ([#111](https://github.com/jslaw42/vante/issues/111)) ([566bc99](https://github.com/jslaw42/vante/commit/566bc99cdfcf2fc885e18dacf7528d4d12136f04))
* **dispatcher:** read the lead in the reset's own transaction on cancellation ([#162](https://github.com/jslaw42/vante/issues/162)) ([880fbd9](https://github.com/jslaw42/vante/commit/880fbd909b4b78789d1297ac99365ad6a6783c99))
* **doctor:** report a dead daemon when docker info exits 0 with ServerErrors ([#107](https://github.com/jslaw42/vante/issues/107)) ([788fa21](https://github.com/jslaw42/vante/commit/788fa214c4854c2a2bf40df2531a54a7c2096cb7))
* include each adapter run's lead in the JSON export ([#135](https://github.com/jslaw42/vante/issues/135)) ([553e627](https://github.com/jslaw42/vante/commit/553e62722ffc3beaf104260a138d9b86d75e996b))
* **project:** remove leftover run dirs on lock and report in doctor ([#114](https://github.com/jslaw42/vante/issues/114)) ([ae8ee18](https://github.com/jslaw42/vante/commit/ae8ee18a0ca45055c443595c9a9fe118c4dee628))
* report completed adapter runs after a per-subject failure ([#134](https://github.com/jslaw42/vante/issues/134)) ([bfa9528](https://github.com/jslaw42/vante/commit/bfa95280eafaac9e978eb5d6049095f0c4c17649)), refs [#124](https://github.com/jslaw42/vante/issues/124)
* **setup:** keep vante init going past the setup offer and tighten keychain detection ([#109](https://github.com/jslaw42/vante/issues/109)) ([7be9d18](https://github.com/jslaw42/vante/commit/7be9d18eda8744420eab4bfef661fbaac5592015))

## 0.1.0 (2026-12-17)


### Features

* bootstrap the vante CLI with tooling, CI and release pipeline ([#1](https://github.com/jslaw42/vante/issues/1)) ([8e5e263](https://github.com/jslaw42/vante/commit/8e5e2636494dde1a0f98023426ee28956e44bc8a))
* **cli:** add vante doctor ([#70](https://github.com/jslaw42/vante/issues/70)) ([308aa62](https://github.com/jslaw42/vante/commit/308aa62dda168ddd47275edcbf488d064ca74208))
* **cli:** add vante export --format json and a hidden dev run command ([#26](https://github.com/jslaw42/vante/issues/26)) ([7ba622d](https://github.com/jslaw42/vante/commit/7ba622dc5d4db4a96767a68c9277de40d1551e63))
* **cli:** add vante init and vante inv new with typed seeds ([#24](https://github.com/jslaw42/vante/issues/24)) ([4fcc7a0](https://github.com/jslaw42/vante/commit/4fcc7a027dffcf6671b39a67054dadeb062eb2d5))
* **cli:** add vante ls, vante graph and store graph queries ([#62](https://github.com/jslaw42/vante/issues/62)) ([09ebfe2](https://github.com/jslaw42/vante/commit/09ebfe2cde7c9ffa87ce699a15a82088dc639312))
* **cli:** add vante tools pull, list and info ([#66](https://github.com/jslaw42/vante/issues/66)) ([a7bcfb4](https://github.com/jslaw42/vante/commit/a7bcfb436fd19d4a9ad6ea00671e4af6d4481abd))
* **egress:** run proxied container adapters through an internal network and the egress forwarder ([#67](https://github.com/jslaw42/vante/issues/67)) ([566f82a](https://github.com/jslaw42/vante/commit/566f82a20a2f3d75b9edea566fb94f562416c69c))
* **egress:** send native adapter runs through egress profiles that fail closed ([#57](https://github.com/jslaw42/vante/issues/57)) ([3ee6e82](https://github.com/jslaw42/vante/commit/3ee6e827993747f83cb49b6cd13eff852acfdd43))
* **export:** add vante export --format graphml ([#58](https://github.com/jslaw42/vante/issues/58)) ([d1a659a](https://github.com/jslaw42/vante/commit/d1a659aeabb57b14860478e001aa459f32328b3f))
