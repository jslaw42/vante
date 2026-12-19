# Changelog

## [0.1.1](https://github.com/jslaw42/vante/compare/v0.1.0...v0.1.1) (2026-12-19)


### Features

* **agents:** add framework-free agent tools for graph and lead queries ([#102](https://github.com/jslaw42/vante/issues/102)) ([40a445c](https://github.com/jslaw42/vante/commit/40a445c8c11387aace7d12b0dbbe1d147b96432b))
* **agents:** add the lead agent with chat turns, report turns and the brief ([#117](https://github.com/jslaw42/vante/issues/117)) ([5cbd021](https://github.com/jslaw42/vante/commit/5cbd02169348737b6094c64a3a4a4ee5a8da5227))
* **agents:** add the specialist runtime, lead dispatcher and dev lead ([#116](https://github.com/jslaw42/vante/issues/116)) ([5cdc121](https://github.com/jslaw42/vante/commit/5cdc1218ac16fe5558eba7cd97759e9eaf106767))
* **blackboard:** propose leads for new entities and auto-approve passive leads ([#106](https://github.com/jslaw42/vante/issues/106)) ([3afde00](https://github.com/jslaw42/vante/commit/3afde00c33ff3a604904155ab9a2f1e0e5b78ad2))
* **cli:** add vante setup ([#103](https://github.com/jslaw42/vante/issues/103)) ([b33cbff](https://github.com/jslaw42/vante/commit/b33cbffa197a7fb8c32a1f88fff6b0bdb095f025))
* **doctor:** report disabled specialists when container runtime is unavailable ([#112](https://github.com/jslaw42/vante/issues/112)) ([e294147](https://github.com/jslaw42/vante/commit/e2941470089e23dd6f92b268f6520e586a63f23b))
* **llm:** enforce fail-closed llm.egress independent of adapter egress ([#93](https://github.com/jslaw42/vante/issues/93)) ([0c879b0](https://github.com/jslaw42/vante/commit/0c879b02b0921fad3674c8554d14759e7003f7a5))
* **pricing:** price model and adapter usage offline ([#98](https://github.com/jslaw42/vante/issues/98)) ([65de024](https://github.com/jslaw42/vante/commit/65de024b0ad86443fea7f2d25bf213be4bfb1519))
* **project:** add project lock, checkpoints.db checkpointer and running lead recovery ([#113](https://github.com/jslaw42/vante/issues/113)) ([903d784](https://github.com/jslaw42/vante/commit/903d784f77739569b9e0a8e90d1dcc21d97cc8f6))
* **redaction:** redact configured secrets before storage, logs and error output ([#99](https://github.com/jslaw42/vante/issues/99)) ([371879d](https://github.com/jslaw42/vante/commit/371879de9ab1a9289a71eeac5c03a8c03d19b37f))
* **session:** add vante open with the session and lead backlog commands ([#118](https://github.com/jslaw42/vante/issues/118)) ([6c3fb14](https://github.com/jslaw42/vante/commit/6c3fb1489e707cd6508bc67f0f16a1e2b47c34d1))
* **session:** ask before pulling missing adapter images ([#120](https://github.com/jslaw42/vante/issues/120)) ([a774ebc](https://github.com/jslaw42/vante/commit/a774ebc2fe55eaaff221976fa353d61217b1dd6b))
* **session:** chat with the lead agent, run report turns and resume ([#121](https://github.com/jslaw42/vante/issues/121)) ([8789ed4](https://github.com/jslaw42/vante/commit/8789ed486cfd5fac04e1cc3cc332dbb7a547a020))
* **specialists:** add specialist definitions, infra-mapper and capabilities ([#83](https://github.com/jslaw42/vante/issues/83)) ([60499c7](https://github.com/jslaw42/vante/commit/60499c72a0651a722db1ff40a7928445b08e37f6))
* **store:** add leads, audit log, brief, usage and inv new --purpose ([#92](https://github.com/jslaw42/vante/issues/92)) ([7488bde](https://github.com/jslaw42/vante/commit/7488bde1346326a5649829ce8084f380fd2d4e45))
* **tools:** record per-platform image download sizes in images.lock ([#76](https://github.com/jslaw42/vante/issues/76)) ([ad6df52](https://github.com/jslaw42/vante/commit/ad6df523c767cbdd398cb0ac2147d97002465857))


### Bug Fixes

* **container:** finish proxied teardown on cancellation and isolate CLI process group ([#96](https://github.com/jslaw42/vante/issues/96)) ([58ae21d](https://github.com/jslaw42/vante/commit/58ae21d71b794df2c77e85ab7711ebfbc1e932f0))
* **container:** kill container CLI process group and close pipes on timeout ([#111](https://github.com/jslaw42/vante/issues/111)) ([566bc99](https://github.com/jslaw42/vante/commit/566bc99cdfcf2fc885e18dacf7528d4d12136f04))
* **doctor:** report a dead daemon when docker info exits 0 with ServerErrors ([#107](https://github.com/jslaw42/vante/issues/107)) ([788fa21](https://github.com/jslaw42/vante/commit/788fa214c4854c2a2bf40df2531a54a7c2096cb7))
* **project:** remove leftover run dirs on lock and report in doctor ([#114](https://github.com/jslaw42/vante/issues/114)) ([ae8ee18](https://github.com/jslaw42/vante/commit/ae8ee18a0ca45055c443595c9a9fe118c4dee628))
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
