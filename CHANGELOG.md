# Changelog

## [0.3.1](https://github.com/jslaw42/vante/compare/v0.3.0...v0.3.1) (2026-12-25)


### Features

* add breaches, exposed_in and adapter contract 1.3 ([#309](https://github.com/jslaw42/vante/issues/309)) ([ff7cd8c](https://github.com/jslaw42/vante/commit/ff7cd8c3f89bca29441ad80d0b77254ba88a26cf))
* add the French and German registry identifiers ([#324](https://github.com/jslaw42/vante/issues/324)) ([b3812c3](https://github.com/jslaw42/vante/commit/b3812c37c1ab9ba3cd1e2e6a486ce486403db040))
* add the gravatar adapter to email-recon ([#310](https://github.com/jslaw42/vante/issues/310)) ([9dbf846](https://github.com/jslaw42/vante/commit/9dbf8466e06537e47e45094011e01b89beec6951))
* add the person-profiler specialist ([#342](https://github.com/jslaw42/vante/issues/342)) ([bb8ab16](https://github.com/jslaw42/vante/commit/bb8ab1621285ee0cfe24e9afa766989197ebde90))
* add the shodan adapter to infra-mapper ([#327](https://github.com/jslaw42/vante/issues/327)) ([3ba5a35](https://github.com/jslaw42/vante/commit/3ba5a359b5f13eccab8d93b035ab01f750bf6c77))
* add the xposedornot adapter to email-recon ([#321](https://github.com/jslaw42/vante/issues/321)) ([b1d463f](https://github.com/jslaw42/vante/commit/b1d463f0aab05c33b1633cfb1df92482159ce37f))
* let a later run replace an adapter's snapshot attributes ([#319](https://github.com/jslaw42/vante/issues/319)) ([d5e9399](https://github.com/jslaw42/vante/commit/d5e9399b939ace25d5e3949b0f1b5240057e2aaa))
* log unexpected errors that are only shown as messages ([#335](https://github.com/jslaw42/vante/issues/335)) ([7ebb855](https://github.com/jslaw42/vante/commit/7ebb855e1f756f46a30acbd701186c53601e6f69))
* look up French companies and let org-profiler choose registers ([#330](https://github.com/jslaw42/vante/issues/330)) ([688572b](https://github.com/jslaw42/vante/commit/688572bd910360b8e50bf4ba6b473aaf83a2fe11))
* search Companies House by person ([#315](https://github.com/jslaw42/vante/issues/315)) ([f030d87](https://github.com/jslaw42/vante/commit/f030d871970b1320ade192ffd00b12a4bc384f4b))
* search the French register by person ([#337](https://github.com/jslaw42/vante/issues/337)) ([88a66bd](https://github.com/jslaw42/vante/commit/88a66bd2c37951922f88d4d0aac812766d2d2051))
* **session:** accept ID ranges in /run and parse vante IDs in one place ([#328](https://github.com/jslaw42/vante/issues/328)) ([8a39d95](https://github.com/jslaw42/vante/commit/8a39d959ae600fd3e72f4ddb9d92cff4dc0e66d2))
* **tools:** show a source's terms of use in tools info ([#308](https://github.com/jslaw42/vante/issues/308)) ([908fd0e](https://github.com/jslaw42/vante/commit/908fd0e7915b1bfc94897164b45727c06e6afd87))


### Bug Fixes

* **agents:** redact every tool refusal that repeats the model's input ([#365](https://github.com/jslaw42/vante/issues/365)) ([e355467](https://github.com/jslaw42/vante/commit/e355467bcad9767891eeada2a37199e01217ca5f))
* delimit untrusted text in specialist prompts ([#314](https://github.com/jslaw42/vante/issues/314)) ([8dd7414](https://github.com/jslaw42/vante/commit/8dd7414d908cefa0d0c7efca57bd226397c602a0))
* **llm:** check certificates in vante's process for proxied LLM calls ([#366](https://github.com/jslaw42/vante/issues/366)) ([ed6e9e1](https://github.com/jslaw42/vante/commit/ed6e9e12ca7e8490d2974ea15ecbcc20aafb782b))
* **redaction:** redact errors and log records holding objects without text ([#367](https://github.com/jslaw42/vante/issues/367)) ([22c37e1](https://github.com/jslaw42/vante/commit/22c37e162d6b255f91c3cf7deb6522019b9f2e5f))
* **redaction:** redact escaped and shortened secrets ([#368](https://github.com/jslaw42/vante/issues/368)) ([9e1d638](https://github.com/jslaw42/vante/commit/9e1d6383b34bdcb43c03895522da89c9746a219a))
* refuse to approve a running lead ([#349](https://github.com/jslaw42/vante/issues/349)) ([ee4f5c5](https://github.com/jslaw42/vante/commit/ee4f5c57b4b8188c67806c9db7ff44987a610d61))
* say M7 when /graph and /report are typed ([#323](https://github.com/jslaw42/vante/issues/323)) ([43ce174](https://github.com/jslaw42/vante/commit/43ce17416d9b13d2d10b99ffec7346e90fd9ed0c))
* **session:** accept an answer from the moment its question is painted ([#357](https://github.com/jslaw42/vante/issues/357)) ([726b8ca](https://github.com/jslaw42/vante/commit/726b8ca758f6193994bee6609e9a1125f67a05af))
* **store:** treat out-of-range IDs as unknown IDs ([#313](https://github.com/jslaw42/vante/issues/313)) ([744108f](https://github.com/jslaw42/vante/commit/744108ff70bc2a4fd9ff9ee71a54645be915b091))


### Performance

* **store:** batch the queries behind lists and exports ([#351](https://github.com/jslaw42/vante/issues/351)) ([758d314](https://github.com/jslaw42/vante/commit/758d314d3ed718cacae81cb5c500c0b0597bd40c))
* **store:** load only what prompts and turns need ([#356](https://github.com/jslaw42/vante/issues/356)) ([f9de446](https://github.com/jslaw42/vante/commit/f9de446c61c5d69fa902d32a0a5edd98960e12d9))

## [0.3.0](https://github.com/jslaw42/vante/compare/v0.2.0...v0.3.0) (2026-12-22)


### ⚠ BREAKING CHANGES

* /reject consumes consecutive claim IDs as targets. Use -- before a reason that starts with an ID.

### Features

* **adapters:** add the archive-page adapter ([#221](https://github.com/jslaw42/vante/issues/221)) ([d1662ba](https://github.com/jslaw42/vante/commit/d1662ba051d72b91a5f53a5b7a83d6a656a7b815))
* **adapters:** add the fetch-page adapter ([#228](https://github.com/jslaw42/vante/issues/228)) ([eee4458](https://github.com/jslaw42/vante/commit/eee44583eac0d99b9954217f3f60a6fb850af7f3))
* **adapters:** add the user-scanner adapter for email checks ([#222](https://github.com/jslaw42/vante/issues/222)) ([9a6e355](https://github.com/jslaw42/vante/commit/9a6e355c7c44f75eb53510fa879e770ab6ba3063))
* **adapters:** derive domains from email addresses without network access ([#216](https://github.com/jslaw42/vante/issues/216)) ([8e80cec](https://github.com/jslaw42/vante/commit/8e80cec8a1d142ec73bd6203572a865acb067e2f))
* add platforms, registry identifiers and adapter contract 1.2 ([#209](https://github.com/jslaw42/vante/issues/209)) ([046cc33](https://github.com/jslaw42/vante/commit/046cc3315d6f943c20bbc37767fd521df7f0f24d))
* add RDAP registration lookups and accept IPs in infra-mapper ([#230](https://github.com/jslaw42/vante/issues/230)) ([d0acc4b](https://github.com/jslaw42/vante/commit/d0acc4b6f70f3e9b7172ce0c868c95adb731d511))
* add the companies-house adapter ([#223](https://github.com/jslaw42/vante/issues/223)) ([e97e3af](https://github.com/jslaw42/vante/commit/e97e3af8367909d4250f56ab427a934b23161fef))
* add the crtsh certificate transparency adapter ([#225](https://github.com/jslaw42/vante/issues/225)) ([16918fb](https://github.com/jslaw42/vante/commit/16918fb210b416de6de58cf6fbaf9faca7a3ec42))
* add the email-recon specialist ([#240](https://github.com/jslaw42/vante/issues/240)) ([a5c4ff1](https://github.com/jslaw42/vante/commit/a5c4ff1bac696c74e6f3a423d632ddaa1faea2a3)), refs [#200](https://github.com/jslaw42/vante/issues/200)
* add the gleif adapter for LEI records ([#224](https://github.com/jslaw42/vante/issues/224)) ([0a76b91](https://github.com/jslaw42/vante/commit/0a76b91eac5901d8abd0b79aca50e25fc83a79af))
* add the maigret username adapter ([#218](https://github.com/jslaw42/vante/issues/218)) ([fa85013](https://github.com/jslaw42/vante/commit/fa85013c4b48f8a690a573ef1b84be5f773977c2))
* add the org-profiler specialist ([#233](https://github.com/jslaw42/vante/issues/233)) ([c2fd8cb](https://github.com/jslaw42/vante/commit/c2fd8cbfff21d10c1bf74515f4cba7cb8d429185)), refs [#199](https://github.com/jslaw42/vante/issues/199)
* add the page-reader specialist ([#234](https://github.com/jslaw42/vante/issues/234)) ([da3a469](https://github.com/jslaw42/vante/commit/da3a46934ee3147aa1d1bea2f3d8a0a9b8c0d5f4))
* add the username-hunter specialist ([#231](https://github.com/jslaw42/vante/issues/231)) ([a107d9c](https://github.com/jslaw42/vante/commit/a107d9c7b35cf4f125455da72712de852243671e))
* add the web-search adapter backed by SearXNG ([#226](https://github.com/jslaw42/vante/issues/226)) ([d15985a](https://github.com/jslaw42/vante/commit/d15985a09b424c950d29b674d5f3b91a3f483d9a)), refs [#191](https://github.com/jslaw42/vante/issues/191)
* back off on rate limits and show adapter usage per investigation ([#217](https://github.com/jslaw42/vante/issues/217)) ([e1e046b](https://github.com/jslaw42/vante/commit/e1e046bf9a3b1d4313705206a1066064dcd20632))
* decide lead scope per adapter and subject ([#219](https://github.com/jslaw42/vante/issues/219)) ([1854d4e](https://github.com/jslaw42/vante/commit/1854d4ef708c9a14ef56d4127046b9b180b0153b))
* hold lead agent proposals for analyst review and surface claim decisions ([#208](https://github.com/jslaw42/vante/issues/208)) ([b119c49](https://github.com/jslaw42/vante/commit/b119c49d24f4ea3c7a40f266b3f168c00566f046))
* let specialists propose claims and read artifact text ([#207](https://github.com/jslaw42/vante/issues/207)) ([31d2c89](https://github.com/jslaw42/vante/commit/31d2c891b4932ca03f2db635cf18efcfc0e7802e))
* list a lead's claims and reject claims in bulk ([#211](https://github.com/jslaw42/vante/issues/211)) ([87927f7](https://github.com/jslaw42/vante/commit/87927f7ba94ef6619adac26c87562fd34b4f9995))
* **session:** complete IDs only after @ or $ ([#239](https://github.com/jslaw42/vante/issues/239)) ([5d2983d](https://github.com/jslaw42/vante/commit/5d2983df136baf08ef86914860d0054ef74933a6))
* **session:** fill the input background and align the footer with it ([#213](https://github.com/jslaw42/vante/issues/213)) ([73c8e1e](https://github.com/jslaw42/vante/commit/73c8e1e7a45fdf46315bbe64b3d8a10cd7efbc44))
* **session:** keep the reading position while new output arrives ([#215](https://github.com/jslaw42/vante/issues/215)) ([4945a6d](https://github.com/jslaw42/vante/commit/4945a6dc9942fb45cd634805674a24a71616e5a0))
* **session:** pick completions with the arrow keys ([#251](https://github.com/jslaw42/vante/issues/251)) ([7076c1a](https://github.com/jslaw42/vante/commit/7076c1a596d3a89811c0103a4bd6ab855eb0793d))
* **session:** print a session summary on quit ([#237](https://github.com/jslaw42/vante/issues/237)) ([68b8ae6](https://github.com/jslaw42/vante/commit/68b8ae6b3ca6bc297927e36f1c5ddbcec5962e83))
* **session:** restyle the session in gray and align wrapped input ([#250](https://github.com/jslaw42/vante/issues/250)) ([b34c578](https://github.com/jslaw42/vante/commit/b34c578e028e4bd23d0bc69710355ed843dddcdf))
* **session:** run vante open on the alternate screen with Textual ([#212](https://github.com/jslaw42/vante/issues/212)) ([78bc1a0](https://github.com/jslaw42/vante/commit/78bc1a0a656de16c50b3d02aedf6135d1fc12219))
* **session:** save the session transcript to a file ([#245](https://github.com/jslaw42/vante/issues/245)) ([901b673](https://github.com/jslaw42/vante/commit/901b6738206541117e67d37802456a3f0d12fa60))
* **session:** search the transcript ([#246](https://github.com/jslaw42/vante/issues/246)) ([9a31af0](https://github.com/jslaw42/vante/commit/9a31af081c5c501c8f6448c35d5616aaefbc511c))
* **session:** show completions above the fixed session input ([#232](https://github.com/jslaw42/vante/issues/232)) ([5ac7147](https://github.com/jslaw42/vante/commit/5ac7147bf95ed2b01cd2032596eaa6b71dcc4d05))
* **session:** show live thinking above the streamed reply ([#235](https://github.com/jslaw42/vante/issues/235)) ([f484e91](https://github.com/jslaw42/vante/commit/f484e91807a81ac340797ab27aae57c014b7996c))
* **session:** show working agents as tabs with a full view each ([#252](https://github.com/jslaw42/vante/issues/252)) ([e4bd789](https://github.com/jslaw42/vante/commit/e4bd78903d67363c6ab9fa916ba72b80ff02ab48))


### Bug Fixes

* **session:** keep the input on screen after a question at startup ([#220](https://github.com/jslaw42/vante/issues/220)) ([70bfcde](https://github.com/jslaw42/vante/commit/70bfcdedd6bb19c577ae97698d554c0c95a3f27e))
* **session:** keep the session open when it asks a question ([#249](https://github.com/jslaw42/vante/issues/249)) ([318c105](https://github.com/jslaw42/vante/commit/318c105dd31376fcf68ec76aeb47947752fba2cc))
* **session:** return to the transcript as soon as a message is sent ([#253](https://github.com/jslaw42/vante/issues/253)) ([f0e2ad6](https://github.com/jslaw42/vante/commit/f0e2ad6a287f27701176c6e3b4fdd48342678e98))
* **session:** separate and mark the turn timing line ([#229](https://github.com/jslaw42/vante/issues/229)) ([40ad13a](https://github.com/jslaw42/vante/commit/40ad13a45803404c2536d162cb77c2ce3dc185b7))
* **session:** start a short transcript at the top of the screen ([#248](https://github.com/jslaw42/vante/issues/248)) ([b228fc6](https://github.com/jslaw42/vante/commit/b228fc668c2ddd38c2be08bc7e787f969f7fec19))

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
