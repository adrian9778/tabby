#!/usr/bin/env bash
set -euo pipefail

# 用法:
#   ./scripts/sync.sh                  # 默认 merge: main 对齐上游, adrian 合并 main(原提交 SHA 不变, 普通推送)
#   SYNC_MODE=rebase ./scripts/sync.sh # 线性历史: SHA 重写, 强推用 --force-with-lease
#   ./scripts/sync.sh --dry-run        # 只打印将做什么, 不改任何状态
#   DOCS_BRANCH=foo ./scripts/sync.sh  # 换工作分支
#   CODEGRAPH_INDEX=off ./scripts/sync.sh
# 边界: 上游只读、从不 push; 写操作只落 fork; main 严格等于 upstream/main; 工作分支对齐只在 DOCS_BRANCH 上做。
# 两种模式都不丢工作分支独有提交; 绝不用 squash。

UPSTREAM_REMOTE="${UPSTREAM_REMOTE:-upstream}"
UPSTREAM_URL="${UPSTREAM_URL:-git@github.com:TabbyML/tabby.git}"
MAIN_REMOTE="${MAIN_REMOTE:-origin}"
MAIN_BRANCH="${MAIN_BRANCH:-main}"
DOCS_BRANCH="${DOCS_BRANCH:-adrian}"
SYNC_MODE="${SYNC_MODE:-merge}"
CODEGRAPH_INDEX="${CODEGRAPH_INDEX:-auto}"
IGNORE_DIRS=(".codegraph" ".progress")

DRY_RUN=0
case "${1:-}" in
  --dry-run) DRY_RUN=1 ;;
  -h|--help) sed -n '4,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  "") ;;
  *) printf 'unknown arg: %s\n' "$1" >&2; exit 2 ;;
esac

log()  { printf '\033[1;34m[sync]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[sync]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[sync]\033[0m %s\n' "$*" >&2; exit 1; }

run() {
  if (( DRY_RUN )); then log "(dry-run) $*"; else log "$*"; "$@"; fi
}

cd_to_git_root() {
  local toplevel
  toplevel="$(git rev-parse --show-toplevel 2>/dev/null)" || die "不在 git 仓库里"
  cd "$toplevel"
}

STASHED=0
STASH_SHA=""
stash_workdir() {
  if [[ -z "$(git status --porcelain)" ]]; then STASHED=0; return; fi
  if (( DRY_RUN )); then log "(dry-run) git stash push --include-untracked ..."; STASHED=0; return; fi
  local out
  out="$(git stash push --include-untracked -m "sync.sh auto-stash $(date '+%F %T')")" || die "stash 失败"
  log "$out"
  STASHED=1
  STASH_SHA="$(git rev-parse 'stash@{0}' 2>/dev/null || true)"
}

restore_one_stash() {
  (( STASHED )) || return 0
  if [[ -z "$STASH_SHA" ]]; then warn "未记录到本次 stash 的 SHA, 跳过自动还原, 请手动 git stash list 检查"; return 0; fi
  local match
  match="$(git stash list --format='%H %gd' | awk -v s="$STASH_SHA" '$1==s{print $2; exit}')"
  if [[ -z "$match" ]]; then warn "本次 stash 已不在栈中, 跳过还原"; STASHED=0; return 0; fi
  if git stash apply --index "$match"; then
    git stash drop "$match" >/dev/null 2>&1 || true
    STASHED=0
  else
    warn "stash 还原有冲突, 本次改动仍完整保留在 $match, 请手动处理(不要 git stash clear)"
  fi
}

BACKUP_BRANCH=""
cleanup_backup() {
  if [[ -n "$BACKUP_BRANCH" ]] && git show-ref --verify -q "refs/heads/$BACKUP_BRANCH"; then
    run git branch -D "$BACKUP_BRANCH"
  fi
}

restore_on_failure() {
  local rc=$?
  trap - EXIT
  git rebase --abort >/dev/null 2>&1 || true
  git merge --abort >/dev/null 2>&1 || true
  git checkout -f "$DOCS_BRANCH" >/dev/null 2>&1 || true
  if [[ -n "$BACKUP_BRANCH" ]] && git show-ref --verify -q "refs/heads/$BACKUP_BRANCH"; then
    git reset --hard "$BACKUP_BRANCH" >/dev/null 2>&1 || true
  else
    git reset --hard >/dev/null 2>&1 || true
  fi
  if (( STASHED )); then
    warn "中途失败(rc=$rc), 恢复现场与 stash 改动"
    restore_one_stash
  fi
  if [[ -n "$BACKUP_BRANCH" ]]; then
    warn "$DOCS_BRANCH 已恢复到同步前状态, $BACKUP_BRANCH 保留作回滚锚点, 确认后 git branch -D $BACKUP_BRANCH"
  fi
  exit "$rc"
}

sync_main() {
  run git fetch --no-tags "$UPSTREAM_REMOTE" --prune
  run git fetch "$MAIN_REMOTE" --prune
  if (( DRY_RUN )); then
    if ! git remote | grep -qx "$UPSTREAM_REMOTE"; then
      local up_sha
      up_sha="$(git ls-remote "$UPSTREAM_URL" "refs/heads/$MAIN_BRANCH" 2>/dev/null | awk '{print $1}')"
      if [[ -z "$up_sha" ]]; then
        warn "(dry-run) 读不到 $UPSTREAM_URL 的 $MAIN_BRANCH, 无法预演"
      elif [[ "$up_sha" == "$(git rev-parse "$MAIN_BRANCH")" ]]; then
        log "(dry-run) $MAIN_BRANCH 已与上游 $up_sha 一致"
      else
        warn "(dry-run) $MAIN_BRANCH 将 reset --hard 到上游 $up_sha (当前 $(git rev-parse --short "$MAIN_BRANCH"))"
        local ahead_d
        ahead_d="$(git rev-list --count "${MAIN_BRANCH}" --not --remotes 2>/dev/null || echo 0)"
        [[ "$ahead_d" -gt 0 ]] && warn "(dry-run) 本地 $MAIN_BRANCH 有 $ahead_d 个未推送提交将被丢弃"
      fi
    fi
    log "(dry-run) 跳过 $MAIN_BRANCH 与上游比对/硬重置(需要真实 fetch 后的新 ref)"
    run git push --force-with-lease "$MAIN_REMOTE" "$MAIN_BRANCH"
    return 0
  fi
  local local_main upstream_main ahead
  local_main="$(git rev-parse "$MAIN_BRANCH")"
  upstream_main="$(git rev-parse "$UPSTREAM_REMOTE/$MAIN_BRANCH")"
  if [[ "$local_main" == "$upstream_main" ]]; then
    log "$MAIN_BRANCH 已与上游一致"
  else
    ahead="$(git rev-list --count "${UPSTREAM_REMOTE}/${MAIN_BRANCH}..${MAIN_BRANCH}")"
    if [[ "$ahead" -gt 0 ]]; then
      warn "本地 $MAIN_BRANCH 有 $ahead 个 fork 独有提交, 将被 reset --hard 丢弃(reflog 可找回)"
    fi
    run git checkout "$MAIN_BRANCH"
    run git reset --hard "$UPSTREAM_REMOTE/$MAIN_BRANCH"
  fi
  run git push --force-with-lease "$MAIN_REMOTE" "$MAIN_BRANCH"
}

sync_work() {
  if ! git show-ref --verify -q "refs/heads/$DOCS_BRANCH"; then
    if git ls-remote --exit-code --heads "$MAIN_REMOTE" "$DOCS_BRANCH" >/dev/null 2>&1; then
      run git checkout -b "$DOCS_BRANCH" "$MAIN_REMOTE/$DOCS_BRANCH"
    else
      run git checkout -b "$DOCS_BRANCH" "$MAIN_BRANCH"
      run git push -u "$MAIN_REMOTE" "$DOCS_BRANCH"
    fi
    return 0
  fi
  run git checkout "$DOCS_BRANCH"
  run git fetch "$MAIN_REMOTE" --prune
  if (( DRY_RUN )); then
    log "(dry-run) 跳过 $DOCS_BRANCH 与远端比对/对齐(需要真实 fetch 后的新 ref)"
    return 0
  fi
  if git ls-remote --exit-code --heads "$MAIN_REMOTE" "$DOCS_BRANCH" >/dev/null 2>&1; then
    if [[ "$(git rev-parse "$DOCS_BRANCH")" != "$(git rev-parse "$MAIN_REMOTE/$DOCS_BRANCH")" ]]; then
      die "本地 $DOCS_BRANCH 与 $MAIN_REMOTE/$DOCS_BRANCH 不一致, 先手动处理再同步"
    fi
  else
    run git push -u "$MAIN_REMOTE" "$DOCS_BRANCH"
  fi
  if [[ "$(git rev-parse "$MAIN_REMOTE/$DOCS_BRANCH")" == "$(git rev-parse "$MAIN_BRANCH")" ]]; then
    log "$DOCS_BRANCH 已与 $MAIN_BRANCH 一致"; return 0
  fi

  local backup base unique
  backup="${DOCS_BRANCH}-backup"
  run git branch -f "$backup" "$DOCS_BRANCH"
  BACKUP_BRANCH="$backup"
  base="$(git merge-base "$DOCS_BRANCH" "$MAIN_BRANCH")"
  unique="$(git rev-list --count "$base..$DOCS_BRANCH")"
  if [[ "$unique" -eq 0 ]]; then
    log "无独有提交, 快进到 $MAIN_BRANCH"
    run git reset --hard "$MAIN_BRANCH"
    run git push "$MAIN_REMOTE" "$DOCS_BRANCH"
    cleanup_backup
    return 0
  fi

  if [[ "$SYNC_MODE" == "rebase" ]]; then
    log "$DOCS_BRANCH 有 $unique 个独有提交, [rebase] 重放到 $MAIN_BRANCH 之后(历史重写, 需强推)"
    run git rebase "$MAIN_BRANCH"
    run git push --force-with-lease "$MAIN_REMOTE" "$DOCS_BRANCH"
    run git reset --hard "$MAIN_REMOTE/$DOCS_BRANCH"
  else
    log "$DOCS_BRANCH 有 $unique 个独有提交, [merge] 把 $MAIN_BRANCH 合并进来(原提交 SHA 不变, 普通推送)"
    if git merge-base --is-ancestor "$MAIN_BRANCH" "$DOCS_BRANCH"; then
      log "$MAIN_BRANCH 已包含在 $DOCS_BRANCH 中, 无需合并"
    else
      run git merge "$MAIN_BRANCH" --no-edit -m "merge: 同步 $MAIN_BRANCH 到 $DOCS_BRANCH"
    fi
    run git push "$MAIN_REMOTE" "$DOCS_BRANCH"
  fi
  cleanup_backup
}

leaked_under() {
  git ls-files --others --exclude-standard 2>/dev/null | grep -E "(^|/)${1}/" || true
}

ensure_ignored() {
  local name="$1" cur leaked
  cur="$(git branch --show-current)"
  leaked="$(leaked_under "$name")"
  [[ -n "$leaked" ]] || return 0
  if [[ "$cur" == "$MAIN_BRANCH" ]]; then
    warn "$name/ 下有未跟踪文件, 但当前分支是 $MAIN_BRANCH(reset --hard 会抹掉 .gitignore 改动): 请在 $DOCS_BRANCH 的 .gitignore 里加 $name/"
    return 0
  fi
  printf '%s\n' "$leaked" | while IFS= read -r p; do warn "未跟踪: $p"; done
  printf '\n%s/\n' "$name" >> "$PWD/.gitignore"
  warn "$name/ 未被 gitignore 覆盖, 已在 $cur 的 .gitignore 追加 $name/(未提交)"
}

finalize_codegraph() {
  local d
  for d in "${IGNORE_DIRS[@]}"; do
    ensure_ignored "$d"
  done
  if [[ "$CODEGRAPH_INDEX" != "off" ]]; then
    if ! command -v codegraph >/dev/null 2>&1; then
      [[ "$CODEGRAPH_INDEX" == "on" ]] && die "CODEGRAPH_INDEX=on 但 PATH 上没有 codegraph"
      return 0
    fi
    run codegraph status || warn "codegraph status 失败, 忽略"
    if [[ -d .codegraph ]]; then
      run codegraph sync || warn "codegraph sync 失败, 索引可能滞后, 同步本身已成功"
    else
      run codegraph init -y || warn "codegraph init 失败, 索引可能滞后, 同步本身已成功"
    fi
  fi
}

main() {
  case "$SYNC_MODE" in merge|rebase) ;; *) die "SYNC_MODE 只能是 merge 或 rebase, 当前: $SYNC_MODE" ;; esac
  cd_to_git_root
  [[ -n "$(git branch --show-current)" ]] || die "detached HEAD, 先切到分支"
  if ! git remote | grep -qx "$UPSTREAM_REMOTE"; then
    [[ -n "$UPSTREAM_URL" ]] || die "未配置 $UPSTREAM_REMOTE 且 UPSTREAM_URL 为空, 请在脚本顶部设置 UPSTREAM_URL"
    run git remote add "$UPSTREAM_REMOTE" "$UPSTREAM_URL"
  fi
  stash_workdir
  trap restore_on_failure EXIT
  sync_main
  sync_work
  trap - EXIT
  restore_one_stash
  finalize_codegraph
  log "完成: $MAIN_BRANCH 已对齐上游, 当前停在 $(git branch --show-current)"
}

main "$@"
