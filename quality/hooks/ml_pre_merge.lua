-- Hook pre-merge do lakeFS: os modelos do ML (ml/models/, ADR-027) só entram no main como o registo os escreve.
-- 1. cada model.joblib que entra ou muda tem, no branch de origem, o seu card.json com o checksum do lakeFS desse
--    ficheiro (model_checksum) — um modelo trocado depois de publicado não passa;
-- 2. cada ponteiro APPROVED que muda aponta para uma versão que existe e cujo modelo bate com o card;
-- 3. nada em ml/models/ se apaga (voltar atrás é aprovar a versão anterior).
-- Protege contra enganos e escritas por fora do registo, não contra quem tenha a chave de administrador (ADR-008).
local lakefs = require("lakefs")
local json = require("encoding/json")
local strings = require("strings")

local repo, source = action.repository_id, action.source_ref

local changed, after = {}, ""
repeat
  local diff_status, page = lakefs.diff_refs(repo, action.branch_id, source, after, "ml/models/", "", 1000)
  if diff_status ~= 200 then error("ML: não consegui comparar o branch com o destino (" .. diff_status .. ")") end
  for _, d in ipairs(page.results) do
    if d.type == "removed" then error("ML: os modelos não se apagam (" .. d.path .. ")") end
    if d.type == "added" or d.type == "changed" then changed[#changed + 1] = d.path end
    after = d.path
  end
until not page.pagination.has_more

if #changed == 0 then return end                  -- nada de ML neste merge

local function valid_sha256(value)
  -- O registry publica hexdigest minúsculo. string.match não existe no runtime Lua do lakeFS; string.sub já é usado
  -- pelos outros hooks, por isso a validação percorre os 64 caracteres sem depender de bibliotecas adicionais.
  if type(value) ~= "string" or #value ~= 64 then return false end
  for i = 1, 64 do
    local c = string.sub(value, i, i)
    if not ((c >= "0" and c <= "9") or (c >= "a" and c <= "f")) then return false end
  end
  return true
end

local function check_model(task, version)
  local base = "ml/models/" .. task .. "/" .. version .. "/"
  local status, content = lakefs.get_object(repo, source, base .. "card.json")
  if status ~= 200 then error("ML: " .. task .. " " .. version .. " sem card.json") end
  local card = json.unmarshal(content)
  if card.model_checksum == nil then error("ML: o card de " .. task .. " " .. version .. " não tem model_checksum") end
  -- T2.1 (2026-12-23): exigir model_sha256 também — alinha o hook com o registry.py (fail-closed no load).
  -- O hook valida a presença e o formato do SHA-256, mas não o recalcula (não lê o conteúdo do modelo).
  -- A verificação dos bytes é do registry.load() em Python, que recalcula e compara antes de joblib.load().
  if card.model_sha256 == nil then error("ML: o card de " .. task .. " " .. version .. " não tem model_sha256") end
  if not valid_sha256(card.model_sha256) then
    error("ML: model_sha256 inválido em " .. task .. " " .. version .. " (esperado 64 caracteres 0-9a-f)")
  end
  local stat_status, raw = lakefs.stat_object(repo, source, base .. "model.joblib")
  if stat_status ~= 200 then error("ML: " .. task .. " " .. version .. " sem model.joblib") end
  if json.unmarshal(raw).checksum ~= card.model_checksum then
    error("ML: o modelo " .. task .. " " .. version .. " não é o que o card descreve (checksum diferente)")
  end
end

for _, path in ipairs(changed) do
  local parts = strings.split(path, "/")       -- ml/models/<tarefa>/<versão>/<ficheiro> ou ml/models/<tarefa>/APPROVED
  if #parts == 4 and parts[4] == "APPROVED" then
    local status, content = lakefs.get_object(repo, source, path)
    if status ~= 200 then error("ML: não consegui ler " .. path) end
    local version = strings.split(content, "\n")[1]     -- o registo escreve "<versão>\n" (string.match não existe aqui)
    if version == "" then error("ML: " .. path .. " vazio") end
    check_model(parts[3], version)
  elseif #parts == 5 and (parts[5] == "model.joblib" or parts[5] == "card.json") then
    check_model(parts[3], parts[4])
  else
    error("ML: caminho inesperado em ml/models/: " .. path)
  end
end
