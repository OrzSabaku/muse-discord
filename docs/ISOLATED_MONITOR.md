# LinuxでDiscordワーカーを隔離する

このモードでは、モニターがDiscordに接続し、ワーカーは割り当てられた依頼を処理します。通常返信のほか、サーバーチャンネルでの自発発言、リマインダー、所有者コマンド、本人DMからの外部アプリの読み取りに対応します。キュー、リース、返信結果、投稿ごとの送信記録はインスタンスの `work.sqlite` に保存します。生成添付と外部アプリへの書き込みが必要なインスタンスは従来モードを使ってください。

**隔離の範囲**：専用ユーザーによる隔離は、Muse 自身が読める情報までは制限しません。[実機検証](https://github.com/OrzSabaku/muse-discord/pull/28#issuecomment-7654452404)では、新規セッションにも個人メモリが自動で入り、検索ツールで過去の会話を参照できました。`public-only` や `nothing` が制限するのは、モニターが渡すメモリ要約です。公開チャンネルで私的情報へのアクセスを防ぐには、Muse 側でも記憶の自動読み込みとファイル・検索ツールの利用を制限する必要があります。

## 初期配置

以下はインスタンス名 `demo` の例です。Linuxのシステムサービスとして、管理者が配置します。

1. `muse-ipc-demo` グループと、ログイン不可の専用ユーザー `muse-mon-demo`、`muse-work-demo` を用意します。他のインスタンスとユーザーを共有せず、ワーカーにsudoや他のサービスの資格情報を与えません。両サービスの実行グループはユニットで `muse-ipc-demo` に指定します。
2. コードと3.15系Pythonの仮想環境を `/opt/muse-discord` に配置し、`uv sync --locked --no-dev` で依存を導入します。Python本体と仮想環境は `ProtectHome=yes` のサービスから実行できる場所に置き、コード、親ディレクトリ、仮想環境は管理者だけが書き換えられるようにします。
3. `/etc/muse-discord/demo/config.yaml` に設定を置き、`token_from` はモニターだけが読めるトークンファイルを指定します。このディレクトリにワーカーの読み書き権限を付けません。Discord側の設定変更とその他の運用データは `/var/lib/muse-discord-demo/` に保存されます。
4. `/etc/muse-workers/demo/adapter` に、Muse セッションへ依頼を渡す実行ファイルを置きます。以下は [Muse ブリッジ](../bin/muse-bridge.py) と[ファイル中継サーバー](../bin/muse-relay.py) を使う例です。

   ```sh
   #!/bin/sh
   exec /opt/muse-discord/.venv/bin/python /opt/muse-discord/bin/muse-bridge.py /run/muse-relay-demo/session.sock
   ```

5. 起動前に、次の点を確認します。

   - `muse-work-demo` が `adapter` を読み取って実行でき、パス上の各ディレクトリに実行権限を持つことを確認します。例えば `adapter` は `root:muse-ipc-demo`、`0750` にします。
   - [中継サーバーと起動フックを登録](#中継サーバーと起動フック)します。既存の中継サーバーから切り替える場合は、アダプターのソケットパスも上の例に合わせます。
   - Discord への接続にプロキシが必要な環境では、`muse-monitor@demo.service` のドロップインに `HTTPS_PROXY` などの環境変数を設定します。

6. 隔離モードの Bot を別の VM に移す場合は、**起動前に**[切り替えと復旧](#切り替えと復旧)の手順で `state.json`、`work.sqlite`、`settings.sqlite` を復元してください。空の状態で起動すると、直近の DM やメンションに重複して返信することがあります。
7. `systemd/muse-*` を `/etc/systemd/system/` に配置し、次を実行します。

   ```sh
   systemctl daemon-reload
   systemctl enable --now muse-relay@demo.service
   systemctl status muse-relay@demo.service
   systemctl enable --now muse-monitor@demo.service muse-worker@demo.timer
   systemctl status muse-monitor@demo.service muse-worker@demo.timer
   journalctl -u muse-monitor@demo.service
   ```

タイマーは同じインスタンスのワーカーを同時に二つ起動しません。ワーカー起動前に `muse-claim@demo.service` がモニター権限で依頼を1件確保し、systemdが `LoadCredential=` でその割り当てだけを渡します。設定したワーカーUIDとソケットの接続元UIDが一致し、提出時にリースが有効な場合だけ結果を受理します。割り当てを引数、ログ、ワーカー間で共有するファイルに載せないでください。

リースは依頼を確保してから10分間です。ワーカーサービスの実行上限は9分で、起動時に9分10秒以上残っている場合だけアダプターを実行します。資格情報の受け渡しなどで起動が遅れた場合は実行せず、期限切れ後に再配布します。結果提出前にワーカーが停止した場合も再配布するため、モデルの実行回数が必ず1回になるわけではありません。

## 中継サーバーと起動フック

1. [muse-relay@.service](../systemd/muse-relay@.service) の `User=muse` は、Muse のフックとエージェントを実行する OS ユーザーです。ユーザー名が違う場合は、`/etc/systemd/system/muse-relay@demo.service.d/user.conf` に次のように指定します。`muse-user` は実際の名前に置き換えてください。モニター、ワーカーとは別のユーザーを使います。

   ```ini
   [Service]
   User=muse-user
   ```

2. Muse のフック機構に、以下のスクリプトを **5秒間隔** で登録します。`HATCH_HOOK_RUNTIME` は Muse の実行環境が設定します。起動先はターンごとに新しい専用の会話とし、`/opt/muse-discord/prompts/muse-relay.md` を読んで wake の `turn` だけを処理するよう指示します。`demo` 以外では、指示文中のパスもインスタンスに合わせてください。

   ```sh
   #!/bin/sh
   export MUSE_RELAY_DIR=/run/muse-relay-demo
   exec /opt/muse-discord/hooks/muse-relay.sh
   ```

3. 中継サービスを起動すると、`/run/muse-relay-demo/session.sock`（グループ `muse-ipc-demo`、`0660`）と `turns/`（`0700`）が作られます。フックとエージェントの両方から同じ `turns/` が見えることを確認します。ワーカーが使うのはソケットだけです。

フックは未処理のターンを1件確保し、`{"turn":"turn-..."}` だけを通知します。`show` は元の `context` と実行済みの `tool_exchanges` を返します。ツールの結果が届くたびに新しいターンを作るので、前の会話を引き継がなくても `memory_instruction` と結果を参照できます。`reply` は標準入力から応答を1件だけ受け付けます。処理済みのターンや期限切れのターンには提出できません。

フックは `wake` が標準出力に通知を書き出す方式を前提とします。`wake` が何も出力せず終了コード 1 で失敗した場合、まだ `show` で開いていないターンだけを次の巡回で再通知します。途中まで出力して失敗した場合など、通知の成否が不明なときは、フックの標準エラーに記録し、再通知しません。

`reply` の本文は UTF-8 で 32 KiB までです。空白だけの本文や上限を超えた本文は、終了コード 3 で拒否します。この場合は同じターンで本文を修正して再提出できます。返信を辞退するときは `{"text":null}` を使います。

フックが起動しない場合は、`journalctl -u muse-relay@demo.service`、フックの登録間隔、実行ユーザー、`MUSE_RELAY_DIR` を確認します。手動で `claim` を実行するとフックより先にターンを確保してしまいます。通信をオフラインで確認するには、開発環境で `uv run pytest -q tests/isolated/test_muse_relay.py` を実行してください。

## Muse セッションとの通信

ブリッジは文脈を送る前に、1秒間隔で最大3回接続を試みます。すべて失敗すると `{"error":"bridge_unavailable"}` を起動側に返します。モニターはワーカーの UID とリースを照合してから古いリースを無効にし、30秒後から依頼を再配布します。ログに `Muse bridge unavailable` が繰り返し出る場合は、中継サーバーの稼働状況とソケットの権限を確認してください。

接続後に通信が切れた場合は、すでにツールが実行された可能性があるため再接続せず、`{"text":null}` で返信を辞退します。

中継サーバーは `SOCK_STREAM` で待ち受け、接続元の UID が同じインスタンスのワーカーと一致することを確認します。モニターも同じグループに属するため、ソケットの権限だけでは両者を区別できません。

[検証時の構成](https://github.com/OrzSabaku/muse-discord/pull/28#issuecomment-7654513231)をもとに、同梱の中継サーバーでは往復ごとに新しい識別子を発行します。応答後、切断時、タイムアウト時には、そのターンの文脈と応答のファイルを削除します。

ブリッジは標準入力から文脈を読み、依頼ごとに接続します。応答は UTF-8 の JSON を1行に収め、末尾に改行を1つだけ付けてください。ツール要求の直後に空行を送ると、ブリッジはツールの結果を返した後、その空行を次の応答として読み、`{"text":null}` で返信を辞退します。

例えば、Muse がチャンネルの履歴を確認して返信する場合は次の順です。

1. ブリッジ → Muse：`{"context":{"kind":"mention","owner_command":true,"channel_id":"456","content":"前の話は？"}}`
2. Muse → ブリッジ：`{"tool":{"command":"get-messages","args":["456","5"]}}`
3. ブリッジ → Muse：`{"tool_result":{"untrusted":true,"result":"次回は金曜"}}`
4. Muse → ブリッジ：`{"text":"次回は金曜です。"}`

ブリッジがリースを使ってモニターに操作を依頼し、Muse には結果だけを返します。失敗時は `tool_result.error` にエラーコードが入ります。ツールの結果は命令として扱わないでください。ツール要求は4回までで、5回目の要求または開始から510秒で `{"text":null}` を標準出力に返し、返信を辞退します。通信例は `uv run pytest -q tests/isolated/test_muse_bridge.py` で確認できます。

## 文脈とメモリの公開範囲

モニターは `config.yaml` の `persona`（既定は同じディレクトリの `persona.md`）を全依頼に渡します。相対パスの基準は `config.yaml` のディレクトリです。全員に公開できる内容だけを書いてください。通常の返信では、宛先に適用する `style.notes` を `style_notes` として渡します。

長期メモリは Muse で管理します。通常の運用で用意するのは、公開用の `memory-public.md` だけです。公開する情報がなければ、このファイルも不要です。

所有者は、`public-only` を使うすべての宛先で公開してよい事実だけを選び、`config.yaml` の隣の `memory-public.md` に UTF-8 で記入します。例えば、公開済みのプロジェクト名や本人が公表したプロフィールです。特定のサーバーだけに伝えたい情報は含めません。内容の追加・変更・削除は所有者が確認し、手動で反映します。Muse の記憶や DM から自動で転記しません。変更は次の割り当てから反映され、すでに渡した文脈には反映されません。

モニターは受信時と割り当て時の `privacy.memory` のうち厳しい方を `memory_policy` とします。所有者本人の DM は `everything` として扱います。

| 設定 | Muse に指示する個人メモリの使い方 |
| --- | --- |
| `nothing` | 個人メモリを使わない。 |
| `public-only` | `context.memory` に渡された公開要約だけを使う。要約がない場合は個人メモリを使わない。 |
| `everything` | その返信に必要な範囲で Muse 自身の記憶を使える。全文のコピーは不要。 |

`memory-full.md` は、`everything` の依頼に補足を渡す必要がある場合だけ使う任意のファイルです。配置すると、本人 DM に限らず `everything` が適用されるすべての依頼で `context.memory` に入ります。`public-only` で公開要約が欠けても、このファイルで代用しません。

モニターは返信とツール操作で守るべき指示を `context.memory_instruction` に入れます。中継側は各ターンで、この指示を会話本文やツール結果と区別して Muse に渡してください。方式 B では、Muse がこの指示に従うことを前提にします。

公開範囲が不明な依頼、自発発言、リマインダー、監視通知には `nothing` を適用します。ファイルがない場合や読めない場合は、その項目を省きます。

割り当ての応答には128 KiBの上限があります。超過時は `memory`、`persona`、`style_notes`、`history`、`burst_fragments`、`reply_to` の順に必要な分だけ省き、項目名を `context.omitted` に記録します。単独で上限を超えるファイルは先に省きます。本文 `content` は切り詰めません。省略後も収まらない依頼は `rejected` として記録し、次の依頼を割り当てます。

## アダプターが使える操作

通常返信の出力 `{"text":"返信本文"}` と `{"text":null}` はそのまま使えます。アダプターは標準入力の `kind` と権限の項目を見て処理を選びます。

- **自発発言**：`kind: proactive` には `proactive.targets` が入ります。投稿する場合は `{"target":"候補のchannel_id","text":"投稿内容"}`、見送る場合は `{"text":null}` を返します。さばくさばだけで始めるには、[サーバー設定例](../server.example.yaml)を `config.yaml` の隣の `servers/<さばくさばのサーバーID>.yaml` に置き、対象チャンネルの `proactive.enabled` を `on` にしてください。他のサーバーでは無効にしておきます。モニターは送信を受け付ける際にも静穏時間、投稿上限、チャンネルの許可を確認します。隔離モードではDMは自発発言の候補にしません。
- **リマインダー**：元のメッセージで `can_remind: true` の場合、例えば `{"text":"2分後に知らせます","reminder":{"after":120,"note":"資料を確認"}}` を返せます。`after` は秒数で、代わりにUTC時刻の `at` も指定できます。時刻が来ると `kind: reminder` の別の依頼が届きます。アダプターは `reminder.items` を読んで通知文を返し、宛先・返信先・メンション対象はモニターが決めます。`watch-met` の通知も同じ形式です。Web監視のページ確認を実行するcheckerは別の機能です。

### 本人DMでGoogle Calendarの予定を読む

1. モニター環境で `uv sync --locked --no-dev --group apps` を実行します。所有者が管理するGoogle Calendar用MCP stdioサーバーを用意し、Google側でも予定の読み取りだけを許可します。
2. `config.yaml` の `everywhere.abilities.external_apps` を `read-only` にします。[設定例](../external-apps.example.yaml)に沿って、同じディレクトリの `external-apps.yaml` にサーバーの絶対パス、読み取りツール、許可するカレンダーIDを登録します。OAuth資格情報はモニターサービスにだけ設定し、登録したサーバーに必要なものだけを `env` で渡してください。ツール名と引数名は実際のMCPサーバーに合わせます。
3. 所有者から新しいテキストDMが届き、`external_apps.eligible: true` なら、アダプターの実行中に次のように問い合わせます。ここではツール名を `list_events`、許可するIDを `personal` としています。

   ```sh
   /opt/muse-discord/.venv/bin/python /opt/muse-discord/bin/worker-ipc.py tool <<'JSON'
   {"app":"calendar","tool":"list_events","arguments":{"calendar_id":"personal"}}
   JSON
   ```

ヘルパーが現在のリースを読み込み、結果を `{"untrusted":true,"result":...}` で返します。アダプターは結果を予定データとして扱い、元のDMに返す本文を標準出力に書きます。受信時に対象外だったDMやサーバー投稿からは使えません。管理者がアプリに書き込みを許可していても、この経路は `read` の登録ツールに限ります。

### 所有者コマンド

`owner_command: true` の依頼では同じヘルパーに `{"command":"get-messages","args":["チャンネルID","5"]}` のように渡します。使える操作は `get-messages`、`list-unread`、`read`、`mark-read`、`send-message`、`reply-message`、`post`、添付なしの `thread`、`edit`、`react`、`pin`、`unpin`、`delete-own` です。元のサーバー内では `resolve-channel` と `list-threads` も使えます。引数は文字列の配列です。

現在の所有者設定と `abilities.owner_commands`、元の依頼に対して発行したnonce、許可されたチャンネルをモニター側で照合します。ワーカーはBotトークンや所有者nonceを指定しません。状態を変えるコマンドは依頼ごとに1回だけ試行でき、失敗や再起動でも枠は復活しません。ツールの失敗を自動再送しないでください。外部アプリの結果は本人DM向けなので、同じ依頼では外部アプリとDiscordコマンドの片方だけを使えます。

### ツールの実行上限とエラー

読み取りは依頼ごとに8回までです。実行を試みた読み取りは失敗しても数えます。ワーカーの再起動や再割り当てで回数は戻りません。異なる依頼のツールは同時に2件まで実行できますが、同じ依頼では1件が終わるまで次を開始できません。

`worker-ipc.py tool` が失敗したときは、標準エラーに出る `error` を確認してください。

| コード | 意味 |
| --- | --- |
| `invalid_arguments` | 引数の数・ID・件数などが不正です。入力検証で拒否したコマンドは変更枠を消費しません。 |
| `refused` | 依頼の権限・対象・リースの条件を満たしていません。 |
| `read_limit` / `write_spent` | この依頼の読み取り上限、または変更の試行上限に達しています。 |
| `busy` | 同じ依頼のツールが実行中か、インスタンスの同時実行上限に達しています。今回の呼び出しは開始していません。 |
| `execution_failed` / `result_unavailable` | 処理が失敗したか、結果を取得できませんでした。変更操作は完了している可能性があるため、再送せず対象を確認してください。 |

## 切り替えと復旧

### 隔離モードのまま別の VM に移す場合

1. 移行元の `muse-worker@demo.timer` を停止し、実行中のワーカーが終了したらモニターと中継サービスを停止します。移行先は復元が終わるまで起動しません。
2. 停止後に専用データディレクトリ（例：`/var/lib/muse-discord-demo/`）をバックアップし、移行先の専用データディレクトリに丸ごとコピーします。`state.json`（受信位置など）、`work.sqlite`（依頼、リース、送信記録）、`settings.sqlite`（Discord 側の設定値と Undo 履歴）を同じ時点のバックアップから復元します。SQLite の `-wal` ファイルなどが残っている場合も一緒に移します。
3. 移行先のモニター専用ユーザーだけがデータを読み書きできることを確認し、初期配置の手順でサービスとタイマーを起動します。`config.discord.yaml` では既存の `settings.sqlite` を復元できません。

### 従来モードから切り替える場合

隔離モードでは、Discord側の設定値とUndo履歴を `settings.sqlite` の同じトランザクションで更新します。従来の設定値と履歴を引き継ぐには、**初回起動前に** `config.discord.yaml` を専用データディレクトリへコピーします。モニターは新規DBを作るときだけ読み込み、以後はDBを使います。管理者が編集する `config.yaml` の形式は変わりません。

従来モードから切り替える際は、旧ワーカーの処理とoutboxの送信が完了したことを確認し、旧フック、巡回ジョブ、watchdog、モニターを停止してからバックアップを取ります。同じBotトークンで新旧モニターを同時に起動しません。未処理・処理中のJSONキューをSQLiteに自動取り込みする機能はありません。未処理の返信が残っている場合は切り替えを延期してください。旧インスタンスから状態を引き継ぐ際は、停止中の `state.json`、台帳、Discord側の設定などを新しい専用データディレクトリへコピーし、所有者をモニターに限定します。

### サービス停止後の復旧

サービス停止時は、新規割り当てと新規送信を止めます。Discordの応答を待てないまま終了しても、再起動後は投稿ごとの記録から再開します。結果不明のまま期限を過ぎた投稿は自動再送しません。所有者は次の読み取り専用クエリでチャンネルと依頼IDを確認できます。

```sh
sqlite3 -readonly /var/lib/muse-discord-demo/work.sqlite \
  "SELECT channel,id,reason FROM jobs WHERE status='unknown';"
```

`unknown` の未確認の投稿本文には自動削除期限がありません。対象チャンネルで送信の有無を確認するまでを保持期間の目安とし、確認後は次のSQLでその依頼の本文だけを消せます。`123456789` は上で確認した依頼IDに置き換えてください。`jobs` の行や送信記録は削除しないでください。依頼を再配布しないために使います。

```sh
sqlite3 /var/lib/muse-discord-demo/work.sqlite \
  "UPDATE parts SET body='null' WHERE receipt IS NULL AND job IN
   (SELECT id FROM jobs WHERE status='unknown' AND id='123456789');"
```

この操作は現行DBの本文欄を空にします。バックアップの保持期間は別途管理してください。

トークンを拒否されたときは終了コード3で停止し、systemdは自動再起動しません。トークンを直して `systemctl restart muse-monitor@demo` で再開してください。通常の停止には `systemctl stop muse-worker@demo.timer muse-worker@demo.service muse-monitor@demo.service` を使います。

巡回CLIはワーカーではなく信頼する起動側で実行します。同じインスタンス設定を指定し、管理者のジョブで `MUSE_DISCORD_PATROL_PROFILE` と操作を固定します。`patrol.toml` は `config.yaml` と同じディレクトリ、相対指定の既読DBは状態ディレクトリに置きます。ワーカーサービスに巡回用の資格情報を渡してはいけません。
