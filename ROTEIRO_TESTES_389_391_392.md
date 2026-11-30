# Roteiro de testes manuais — issues #389, #391 e #392

- **#389:** correção dos dados de julgamento após o início, com rejulgamento obrigatório do problema.
- **#391:** log de eventos da competição.
- **#392:** exibição dos rejulgamentos no placar e no animator, anúncios às equipes e reinício da
  cerimônia de revelação.

Os comportamentos esperados foram levantados no código deste worktree. O roteiro ainda não foi
executado nas aplicações. Só os quatro cenários da [seção 1](#1-lacuna-confirmada-balão-de-primeiro-a-resolver)
foram confirmados por execução, em um teste automatizado temporário (removido depois).

---

## 1. Lacuna confirmada: balão de primeiro a resolver

Você tinha razão. O ajuste de balões feito ao fim de um rejulgamento **não move o balão de primeiro
(`FIRST_BALLOON`, estrela)**. Ele só trata equipes que perderam o AC e equipes com AC que não têm
nenhum balão ativo. O placar, por outro lado, recalcula a estrela. Resultado: o placar e a fila de
tarefas passam a discordar.

Nos cenários abaixo, A e B são equipes, e o placar sempre passa a mostrar **B** como primeira.

| # | Situação antes | O que a correção causa | Tarefas depois (confirmado) |
|---|---|---|---|
| D1 | A tem estrela não adquirida; B tem balão comum | A perde o AC | Tarefa de A removida. B continua com balão **comum**. **Ninguém tem estrela.** |
| D2 | A tem estrela já entregue; B tem balão comum | A perde o AC | Estrela de A revogada e `Retrieve balloon` criado. B continua **comum**. **Ninguém tem estrela.** |
| D3 | A tem estrela | Uma submissão de B, anterior à de A, passa a AC; A continua com AC | B ganha balão **comum**. **A mantém a estrela.** |
| D4 | A resolveu primeiro, B depois; A tem outra submissão AC posterior à de B | A perde a primeira submissão AC e mantém a segunda | **A mantém a estrela.** B continua comum. |

Os testes automatizados existentes não cobrem a passagem da estrela para outra equipe que já tem
balão.

O caso que funciona: se a nova primeira equipe **não tinha balão nenhum** e o placar ainda não está
congelado, ela recebe a estrela (teste B2).

**Decisão sua, antes de tratar como defeito:** o correto é provavelmente recolher a estrela de A,
entregar a de B e gerar as tarefas correspondentes. Nenhum dos três issues define essa regra. O
roteiro marca esses pontos com ⚠️.

---

## 2. Preparação

### 2.1 Ambiente

Execute os comandos na raiz de um checkout que já inclua as mudanças do #392.

1. Pare as instâncias de `web`, `autojudge` e `animator` iniciadas a partir de outro diretório.
2. Aplique as migrações: `uv run alembic upgrade head`. O head esperado é `202611280007`. O
   comando altera o banco apontado pelo `.env`, portanto faça backup se os dados importarem.
3. Confirme no `.env` que `NOCA_ANIMATOR_ENABLE_CONTROL=true`.
4. Suba, em terminais separados:
   - `uv run noca-web` (porta padrão 8000);
   - `uv run noca-autojudge`;
   - `uv run noca-animator` (porta 8003).

`web`, `autojudge` e `animator` precisam estar todos na versão nova.

### 2.2 Usuários e navegadores

Use perfis ou navegadores separados, para manter as sessões abertas ao mesmo tempo.

| Sessão | Papel |
|---|---|
| S-ADM | Admin da competição |
| S-CJ | Juiz-chefe |
| S-JUIZ | Juiz que **não** é o chefe |
| S-STAFF e S-STAFF2 | Dois usuários staff (balões) |
| S-A, S-B, S-C | Equipes A, B e C (para dois sites, A e B no site 1, C no site 2) |
| S-UBER | UberAdmin |
| Anônimo | Telas do animator |

### 2.3 Competição

Configure uma competição com:

- Duração longa o suficiente para os testes: sugestão de 240 min.
- Congelamento do placar (*stop updating scoreboard*) aos **120 min**.
- Fim das respostas às equipes (*stop answers*) em um momento **posterior** ao congelamento, para
  distinguir as duas coisas.
- **Use AutoJudge verdicts as final** ligado. O teste W9 cobre o caso desligado.
- **Release scoreboard after end** desligado.
- Animator habilitado em `/c/{slug}/admin/animator/`, com cortes de medalha e o segredo de operador
  (global e, se testar sites, de um site).

Você também pode criar uma segunda competição já com o congelamento em poucos minutos, para não
esperar os 120.

### 2.4 Problemas e soluções

Crie cerca de 20 problemas idênticos (soma de dois inteiros), com cores de balão diferentes na
medida do possível. Vale montar um pacote e importá-lo várias vezes. `P1` a `P9` têm uso fixo no
roteiro; os demais são os "problemas livres". Cada cenário de balão usa um problema novo, porque as
tarefas antigas contaminam o cenário seguinte.

Casos de teste de cada problema:

| Caso | Entrada | Saída |
|---|---|---|
| Amostra | `2 2` | `4` |
| Secreto | `2 3` | `5` |

Soluções em Python. Para reenviar, acrescente um comentário diferente, porque código idêntico é
recusado.

```python
# SOMA: aceita nos dados originais, com ou sem o caso extra
a, b = map(int, input().split())
print(a + b)
```

```python
# PRODUTO: errada nos dados originais; passa a ser aceita com o "flip"
a, b = map(int, input().split())
print(a * b)
```

```python
# FRAGIL: aceita nos dados originais; deixa de ser aceita quando existe o caso extra
a, b = map(int, input().split())
print({(2, 2): 4, (2, 3): 5}.get((a, b), 0))
```

Três correções são usadas no roteiro. Todas são feitas em
`/c/{slug}/admin/problems/{problem_id}/judgment/test-cases`.

| Nome | Ação | SOMA | PRODUTO | FRAGIL |
|---|---|---|---|---|
| **FLIP** | Saída do caso secreto de `5` para `6` | AC → WA | WA → AC | AC → WA |
| **+X** | Adicionar o caso extra `3 3` → `6` | AC | WA | AC → WA |
| **−X** | Remover o caso extra | AC | WA | WA → AC |

"Desfazer o FLIP" significa voltar a saída para `5`, o que é outra correção completa.

### 2.5 Como observar o estado "em rejulgamento"

Com o autojudge ligado, o rejulgamento dura poucos segundos. Para inspecionar o estado
intermediário:

1. Espere a fila esvaziar.
2. **Pare o autojudge** (a árvore de processos inteira).
3. Salve a correção.
4. Inspecione as telas.
5. Religue o autojudge.

Prazos normais de atualização:

| O quê | Prazo aproximado |
|---|---|
| Conclusão do rejulgamento registrada pelo Web | até 5 s após o último veredito |
| Placar Web durante a competição | 30 s |
| Placar Web após o fim | 60 s |
| Animator (placar e reinício da cerimônia) | cerca de 5 s |

### 2.6 Ordem de execução

Os blocos dependem do relógio, então siga esta ordem:

1. **Antes do início:** W0.
2. **Antes do congelamento:** W1–W9, A1–A4, B1–B8. Crie também as submissões de preparação de P7,
   P8 e P9 (descritas em cada teste).
3. **Depois do congelamento:** F1–F5, B9–B11. Envie as submissões pós-congelamento de P9.
4. **Depois do fim:** E1, E2, C0–C8, B12 e, por último, E3. As tarefas de B12 precisam ser
   preparadas **antes do fim**.

---

## 3. Web com o relógio correndo

### W0 — Antes do início

1. Como S-ADM, edite um caso de teste de um problema.
2. Abra o resumo das regras no dashboard e o formulário de regras da competição.

**Esperado**
- [ ] A edição salva sem pedir categoria, motivo ou senha, e não gera rejulgamento.
- [ ] As duas telas mostram: *"Judging data can be fixed at any time. A rejudge can change any
  verdict, including Accepted."*
- [ ] Não há histórico "Judging updates".

### W1 — Permissões após o início

1. Abra a página de julgamento de P1 com S-ADM, S-CJ, S-UBER, S-JUIZ, S-STAFF e S-A.

**Esperado**
- [ ] Admin, juiz-chefe e UberAdmin veem o editor com o aviso amarelo *"This change will rejudge N
  submission(s). The reason is public."*, mais categoria, motivo, senha e caixa de confirmação.
- [ ] Juiz comum, staff e equipe são recusados.
- [ ] O juiz-chefe não vê links para telas exclusivas de admin.

### W2 — Validações da confirmação

Preparação em P1: A envia SOMA e B envia PRODUTO (N = 2).

1. Tente o FLIP sem categoria, depois com motivo de menos de 10 caracteres, depois sem marcar a
   caixa.
2. Tente com a senha errada **uma ou duas vezes**. Repetir muito aciona o bloqueio compartilhado
   (429).
3. Abra o editor; em outra sessão, envie mais uma submissão em P1; salve o editor antigo.

**Esperado**
- [ ] Cada tentativa é recusada.
- [ ] Senha errada: *"Current password is incorrect."*
- [ ] Contagem desatualizada: *"The judging data or submission count changed. Reload and confirm
  again."*
- [ ] Depois das recusas, os dados do problema não mudaram. Não há anúncio, linha no histórico,
  coluna esmaecida nem submissão reaberta.
- [ ] As categorias são Test cases, Validator, Checker e Other (sem Limits).

### W3 — Correção completa, estado intermediário

1. Pare o autojudge.
2. Faça o FLIP em P1 com a categoria *Test cases* e um motivo identificável.
3. Abra o placar (admin e equipe), as submissões, as clarificações das equipes e a página de
   julgamento.

**Esperado**
- [ ] Todas as submissões de P1 têm um julgamento novo na fila. O anterior fica como substituído no
  histórico.
- [ ] Em até 30 s, a coluna P1 fica **esmaecida** com o rótulo **Rejudging** no cabeçalho, para
  admin e para equipe. As outras colunas não mudam.
- [ ] Os AC antigos de P1 deixam de contar enquanto o rejulgamento está pendente: a célula aparece
  como pendente e a pontuação e a posição de A caem temporariamente. As equipes não veem o veredito
  antigo como se ainda valesse.
- [ ] Abaixo do placar, **Judging updates** tem uma linha *Started*, com tempo de prova no formato
  `minutos:segundos`, problema (letra e título), "Test cases · seu motivo" e o autor.
- [ ] **Todas** as equipes recebem um anúncio não lido, inclusive as que não submeteram:
  *"Rejudging has started for problem A. A rejudge can change any verdict, including Accepted."*
- [ ] O anúncio não menciona equipes nem submissões.

### W4 — Conclusão

1. Religue o autojudge e espere.

**Esperado**
- [ ] SOMA passa a WA e PRODUTO passa a AC.
- [ ] O esmaecimento some sem recarregar a página.
- [ ] A linha *Started* **permanece** e surge uma linha *Completed* acima dela (mais recentes
  primeiro), com o mesmo autor e motivo.
- [ ] Surge o segundo anúncio: *"Rejudging for problem A is complete. …"*.
- [ ] Ranking, estrela de primeiro a resolver e contadores refletem os vereditos novos.
- [ ] As penalidades usam o horário original das submissões.

### W5 — Correções sobrepostas e correção sem submissões

1. Pare o autojudge; faça o FLIP em P1 e depois desfaça o FLIP. Religue.
2. Faça uma correção em um problema sem submissões (por exemplo, edite a amostra de um problema
   ainda não usado e depois restaure).

**Esperado**
- [ ] No passo 1, a coluna só deixa de estar esmaecida quando o último conjunto termina.
- [ ] Os vereditos finais correspondem aos **últimos** dados; nenhum veredito dos dados
  intermediários prevalece.
- [ ] Há duas linhas *Started* e duas *Completed*.
- [ ] No passo 2, surgem *Started* e *Completed* quase juntas, com dois anúncios, e a coluna não
  fica presa em "Rejudging".

> Se restaurar um problema reservado para um teste de balões, não há problema: ele ainda não tem
> tarefas.

### W6 — Submissão enviada durante o rejulgamento

1. Com o autojudge parado, faça o FLIP em P1. Envie PRODUTO por C. Religue.

**Esperado**
- [ ] A submissão de C é julgada com os dados novos (AC).
- [ ] O rejulgamento conclui normalmente.

### W7 — Override anulado pela correção

1. Escolha uma submissão de P1 e faça um override de veredito, com justificativa.
2. Faça uma correção em P1.
3. Depois de concluir, faça um novo override na mesma submissão.

**Esperado**
- [ ] No passo 2, o veredito manual deixa de valer e prevalece o do autojudge com os dados novos.
- [ ] O relatório de eventos mostra *Override superseded by a rejudge*.
- [ ] O novo override do passo 3 é aceito.
- [ ] Overrides não aparecem no "Judging updates" público.

### W8 — Rejulgamento individual

1. Rejulgue uma única submissão pela tela de revisão, de preferência com o autojudge parado para
   ver o intermediário.

**Esperado**
- [ ] A coluna do problema fica esmaecida até essa submissão terminar.
- [ ] Surgem linhas *Started* e *Completed* com o autor. O motivo aparece apenas como categoria
  (**Other**); o texto digitado **não** é público.
- [ ] As equipes recebem os dois anúncios.
- [ ] Os balões seguem a regra antiga: um AC → WA por rejulgamento individual ou override **não**
  remove nem manda recolher balão.

### W9 — Com confirmação humana

Desligue "Use AutoJudge verdicts as final", ou use outra competição.

1. Faça uma correção em um problema com pelo menos duas submissões já confirmadas.
2. Espere o autojudge terminar e **não** confirme nada.
3. Confirme todas menos uma. Observe. Confirme a última.

**Esperado**
- [ ] No passo 2, o problema continua "Rejudging", não há *Completed* e os balões não mudam.
- [ ] Com uma submissão por confirmar, o estado continua igual.
- [ ] Após a última confirmação, o rejulgamento conclui e os balões são ajustados uma única vez.

### W10 — Relatório de eventos (#391)

1. Abra `/c/{slug}/stats/events` como admin, juiz-chefe e UberAdmin. Filtre por tipo e por problema
   e gere o PDF.
2. Tente abrir como equipe e como staff.
3. Durante a prova, adicione um usuário e altere uma configuração da competição.

**Esperado**
- [ ] Há *Judging data fixed*, *Rejudge after a fix completed*, *Rejudge*, *Rejudge completed*,
  *Verdict override*, *Override superseded by a rejudge*, *Balloon task removed*, *Balloon
  revocation issued*, *User added* e o evento de configuração.
- [ ] Cada ação aparece **uma única vez**. As tentativas recusadas de W2 não aparecem.
- [ ] Os filtros também valem no PDF.
- [ ] Equipe e staff não têm acesso.
- [ ] Eventos restritos ao staff (override, balões, usuários) não aparecem no placar nem no
  animator.

---

## 4. Animator — exibição normal

Abra, sem login:

- `http://localhost:8003/c/{slug}/scoreboard?scope=global`
- `http://localhost:8003/c/{slug}/ceremony?scope=global`
- `http://localhost:8003/c/{slug}/control?scope=global`

### A1 — Antes do início

**Esperado**
- [ ] O placar mostra *"The contest has not started yet."* e não revela a quantidade de problemas
  nem as cores.
- [ ] Não há faixa "Judging updates".

### A2 — Competição sem nenhum rejulgamento

Faça este teste antes de W3, ou em uma competição nova.

1. Envie algumas soluções, AC e WA.

**Esperado**
- [ ] Relógio, nomes, colunas com cores, ranking, medalhas, célula pendente (`?`), tentativas,
  penalidade e destaque de primeiro a resolver aparecem normalmente.
- [ ] As faixas **Waiting for judgment** e **Activity** atualizam ao vivo.
- [ ] O indicador de conexão mostra *Live*.
- [ ] A faixa **Judging updates** fica oculta.
- [ ] Os escopos de site mostram só as equipes do site.

### A3 — Rejulgamento ao vivo

Observe o animator enquanto executa W3 e W4, sem recarregar.

**Esperado**
- [ ] Em cerca de 5 s surge a faixa **Judging updates** com *problema · Started · autor · Test cases
  · motivo*.
- [ ] A coluna do problema fica esmaecida com o rótulo **Rejudging** (cabeçalho e células).
- [ ] Na conclusão, o esmaecimento some, surge *Completed* e o ranking se reordena.
- [ ] As entradas antigas continuam e não se duplicam, mesmo depois de vários minutos.
- [ ] Textos longos são cortados com reticências, e o texto completo aparece ao passar o mouse.
- [ ] Os escopos de site mostram o **mesmo histórico**, inclusive de problemas que só equipes de
  outro site submeteram.
- [ ] Anote como se comportam as faixas *Activity* e *Waiting for judgment* com os vereditos
  repetidos do rejulgamento. Não deve haver acúmulo permanente de pendentes.

> A faixa "Judging updates" mostra o tempo como `minutos:segundos`, e a "Activity" usa `hh:mm`.
> Avalie se a diferença incomoda no projetor.

### A4 — Projetor atrasado ou recarregado

1. Recarregue a página do placar. Abra outra aba nova.
2. Durante um rejulgamento pendente, abra mais uma.
3. Reinicie o animator e deixe a aba antiga se reconectar.

**Esperado**
- [ ] Todas mostram o histórico completo, na mesma ordem.
- [ ] A aba aberta durante o rejulgamento já mostra o esmaecimento.
- [ ] Após a reconexão, o estado se corrige sozinho.
- [ ] O placar nunca volta a um estado anterior.

---

## 5. Placar congelado (relógio correndo)

Preparação em P7, **antes do congelamento**: A envia SOMA (AC) e B envia PRODUTO (WA). **Depois do
congelamento**: C envia SOMA e PRODUTO.

### F1 — Estado congelado de referência

**Esperado**
- [ ] A visão de equipe e o animator mostram o aviso de congelamento. As submissões de C aparecem
  só como `?`.
- [ ] Admin e juiz veem o placar real.
- [ ] No animator, eventos de veredito ficam ocultos (redigidos) e novas submissões não são
  anunciadas.
- [ ] Antes do *stop answers*, cada equipe ainda vê o veredito das próprias submissões em
  Submissions.

### F2 — Correção com o placar congelado

1. Anote o placar público. Pare o autojudge. Faça o FLIP em P7.

**Esperado**
- [ ] Esmaecimento, linha *Started* e anúncios aparecem na visão pública, na de admin e no
  animator, **mesmo congelados**.
- [ ] As submissões de P7 anteriores ao congelamento ficam pendentes.

### F3 — Conclusão com o placar congelado

1. Religue o autojudge.

**Esperado**
- [ ] **Pré-congelamento:** o placar público e o animator **mudam**: A perde o AC e B ganha o AC.
  Isso é intencional.
- [ ] **Pós-congelamento:** as submissões de C continuam como `?` na visão pública e no animator,
  sem revelar o veredito novo pelo placar, pela *Activity*, pelo histórico ou pelos anúncios.
- [ ] A visão de admin mostra os vereditos novos de C.
- [ ] A estrela pública nunca é calculada usando uma submissão pós-congelamento.

### F4 — Problema com submissões apenas pós-congelamento

1. Escolha um problema em que só haja submissões pós-congelamento (envie uma em um problema sem uso)
   e corrija-o.

**Esperado**
- [ ] O rejulgamento é anunciado e listado publicamente.
- [ ] Nenhum veredito aparece. A célula continua `?`.

### F5 — Após o fim do *stop answers*

1. Corrija P7 de novo (desfaça o FLIP) depois do *stop answers*.

**Esperado**
- [ ] As equipes não veem os vereditos das submissões posteriores ao *stop answers*, nem os novos.
- [ ] Anúncios e histórico continuam funcionando.

---

## 6. Depois do fim, com placar ainda não liberado

### E1 — Correção após o fim

1. Deixe o placar Web e o animator abertos. Faça uma correção com o UberAdmin.

**Esperado**
- [ ] A correção é aceita e rejulga tudo.
- [ ] Os anúncios chegam às equipes e contam como não lidos, mesmo após o fim, com autor de
  sistema. O histórico mostra quem pediu.
- [ ] Os dois placares atualizam **sem recarregar**: esmaecimento, histórico e resultado. O
  pós-congelamento continua oculto.

### E2 — Equipe marca o anúncio como lido

**Esperado**
- [ ] O contador de não lidos diminui por equipe. Marcar em A não altera B.

### E3 — Placar final liberado

1. Faça isto **depois** dos testes C, porque liberar mostra o resultado final. Libere o placar com o
   animator aberto.
2. Com o placar liberado, faça mais uma correção.

**Esperado**
- [ ] O animator passa ao resultado final sem recarregar, e o indicador de conexão some.
- [ ] A correção ainda aparece ao vivo no Web (até 60 s) e no animator.
- [ ] Agora os vereditos pós-congelamento novos aparecem.

---

## 7. Cerimônia de revelação

Preparação em P9: antes do congelamento, A envia SOMA e B envia PRODUTO. Depois do congelamento, B e
C enviam SOMA e A envia PRODUTO. Execute os testes após o fim, **sem liberar o placar**.

Pontos que valem para todos os testes:

- O reinício acontece na **conclusão** do rejulgamento, não no início. **Não avance a cerimônia
  enquanto houver um rejulgamento pendente.**
- **Qualquer** rejulgamento concluído reinicia **todas** as cerimônias guardadas (global e de cada
  site). Isso inclui rejulgamento individual, de outro problema, de equipe de outro site ou sem
  mudança de veredito.

### C0 — Cerimônia nunca iniciada

Não pressione **Start reveal** nesta competição ou escopo.

1. Faça uma correção em P9 e espere concluir.
2. Abra o controle e o projetor. Só então pressione **Start reveal**.

**Esperado**
- [ ] Nada é criado automaticamente: o projetor continua sem sessão.
- [ ] **Não** há aviso de reinício.
- [ ] A cerimônia iniciada depois já usa os vereditos novos.
- [ ] O placar de animator mostra o rejulgamento normalmente.

### C1 — Cerimônia criada, mas em *idle*

1. Com a cerimônia iniciada, use **Reset to idle…**.
2. Faça uma correção e espere concluir.

**Esperado**
- [ ] A cerimônia **continua em idle**.
- [ ] O controle mostra *"The ceremony restarted because a rejudge completed."*
- [ ] Depois de iniciar, os dados são os novos.

### C2 — Cerimônia em andamento

1. Inicie, avance até revelar várias células de P9 e anote o estado. Deixe projetor e controle
   abertos.
2. Pare o autojudge e faça o FLIP.
3. Observe, sem enviar comandos.
4. Religue o autojudge e espere cerca de 10 s.

**Esperado**
- [ ] No passo 3, a cerimônia ainda mostra o estado anterior, sem aviso. O placar ao vivo já mostra
  "Rejudging".
- [ ] No passo 4, **a cerimônia volta ao começo**: nada revelado, já em modo de revelação (não
  *idle*), com o cursor no fim da tabela.
- [ ] O estado inicial usa os vereditos pré-congelamento novos. As células pós-congelamento voltam a
  `?`.
- [ ] Projetor e controle atualizam sozinhos.
- [ ] O controle mostra o aviso de reinício, que continua após recarregar a página e digitar o
  segredo.
- [ ] O controle **não** perde a posse do comando: não pede *Take over*.
- [ ] Avançando até o fim, a classificação final bate com o placar de admin.
- [ ] Nenhum comando antigo é aplicado sobre a cerimônia nova.

### C3 — Cerimônia concluída

1. Leve a cerimônia até o fim e faça uma correção.

**Esperado**
- [ ] Ela volta ao começo da revelação, com o aviso. O pódio antigo não fica no projetor.

### C4 — Rejulgamento individual e de outro problema

1. No meio da cerimônia, rejulgue uma única submissão de um problema diferente, cujo veredito não
   vai mudar.

**Esperado**
- [ ] A cerimônia **também reinicia**. Confirme se esse é o comportamento que você quer no dia da
  premiação.

### C5 — Global e sites ao mesmo tempo

1. Inicie a cerimônia global e a de um site. Faça uma correção.

**Esperado**
- [ ] As duas reiniciam, cada uma com seu aviso e suas próprias equipes.

### C6 — Animator parado ou sem navegadores

1. Com a cerimônia em andamento, feche as abas e **pare o animator**.
2. Faça uma correção e espere concluir no Web.
3. Suba o animator e abra o projetor.

**Esperado**
- [ ] Em poucos segundos a cerimônia aparece reiniciada, com dados novos. O estado antigo não é
  aceito.
- [ ] Durante a reconstrução, é admissível ver brevemente *"The ceremony is rebuilding after a
  rejudge. Retry shortly."*

### C7 — Depois de reiniciada

1. Use **Start over…** depois de um reinício automático.

**Esperado**
- [ ] A cerimônia recomeça e o aviso desaparece.

### C8 — Controle remoto Android (opcional)

Requer o app compilado a partir deste worktree.

1. Conecte o app e provoque um reinício com a cerimônia em andamento.

**Esperado**
- [ ] O app mostra o aviso e o estado novo.
- [ ] Um comando preparado para o estado antigo é recusado (*"The ceremony changed. Reload its state
  before sending a command."*) e não é reaplicado.

---

## 8. Balões

### 8.1 Referência das ações

Tela de tarefas: `/c/{slug}/tasks/`.

| Ação | Como fazer | Efeito |
|---|---|---|
| Assumir | **Acquire** | Marca a tarefa como já assumida, de forma permanente |
| Entregar | Abrir a tarefa e usar **Finish** | Tarefa *Finished* |
| Cancelar a entrega | Abrir a tarefa e usar **Release** (antes de finalizar) | A tarefa volta a *On queue* |
| Recolher | Tarefa **Retrieve balloon**: Acquire e Finish | Recolhimento registrado |

Não existe "desfazer" uma entrega já finalizada.

**Regra importante:** uma tarefa **assumida e depois liberada** conta como assumida. O sistema
entende que o balão pode ter saído da mesa. Se a equipe perder o AC, a tarefa **não** é apagada
silenciosamente: surge um *Retrieve balloon*.

Salvo indicação contrária, os ajustes de balão só acontecem na **conclusão** do rejulgamento. Antes
do congelamento, as submissões de preparação são sempre nesta ordem, com o julgamento de cada uma
terminado antes da seguinte:

> **Preparação padrão (PP):** A envia FRAGIL; depois B envia SOMA.
> Resultado: A recebe o balão de **primeiro** (estrela) e B o balão comum. Com **+X**, A perde o AC
> e B mantém.

Para testar um **balão comum** que é perdido, use a preparação invertida:

> **Preparação invertida (PI):** B envia SOMA; depois A envia FRAGIL.
> Resultado: B tem a estrela e A o balão comum. Com **+X**, A perde o balão comum.

### 8.2 Fluxo básico, sem rejulgamento

#### B1 — Criação, entrega e cancelamento

Em P2, faça a PP, com C enviando PRODUTO.

1. Verifique a fila.
2. S-STAFF assume a estrela de A. S-STAFF2 observa.
3. S-STAFF usa **Release**.
4. S-STAFF2 assume e finaliza.
5. Assuma o balão de B. Como admin, use **Force Release**; depois reassuma e finalize.
6. A reenvia SOMA (nova AC).

**Esperado**
- [ ] Existe uma estrela para A e um balão comum para B. Nada para C.
- [ ] Enquanto S-STAFF segura a tarefa, S-STAFF2 vê o cadeado com o nome dele.
- [ ] Após Release ou Force Release, a tarefa volta a *On queue* e pode ser assumida.
- [ ] Após Finish, aparece *Finished*, com quem finalizou.
- [ ] No passo 6, **nenhuma** tarefa nova é criada.
- [ ] As equipes veem apenas as próprias tarefas.

> Não use P2 nos testes seguintes que exijam um problema sem tarefas.

### 8.3 Rejulgamento antes do congelamento

#### B2 — Não assumidos: remoção e nova estrela

Em P3, faça a PP, **sem** enviar a submissão de B. Em seguida, C envia PRODUTO (WA). Existe só a
estrela de A.

1. Não assuma nada. Faça o **FLIP**.

**Esperado**
- [ ] A estrela de A **desaparece** da fila, sem *Retrieve balloon*.
- [ ] C ganha o AC e, não tendo balão, recebe a **estrela**.
- [ ] O relatório mostra *Balloon task removed* para A.

#### B3 — ⚠️ Não assumidos: estrela para quem já tem balão (D1)

Em P4, faça a PP, sem assumir nada. Aplique **+X**.

**Esperado (comportamento atual)**
- [ ] A tarefa de A é removida.
- [ ] B continua com balão **comum**, embora o placar mostre a **estrela em B**. ⚠️ Nenhuma estrela
  na fila.

**Variação com balão comum:** faça a PI em um problema livre e aplique +X.

- [ ] O balão comum de A é removido, e a estrela de B fica intacta. Este resultado está correto.

#### B4 — ⚠️ Entregues: recolhimento (D2)

Em P5, faça a PP. **Entregue** os dois balões. Aplique **+X**.

**Esperado**
- [ ] Surge **uma** tarefa **Retrieve balloon** para A, e a tarefa original de A sai da lista.
- [ ] A tarefa de B não muda.
- [ ] A equipe A **não vê** o recolhimento na lista, nem acessando diretamente.
- [ ] Staff, admin e juiz-chefe veem a tarefa, com a instrução *"Retrieve the balloon for …"*.
- [ ] O relatório mostra *Balloon revocation issued*.
- [ ] ⚠️ B continua como comum: ninguém tem a estrela.
- [ ] Assumir, liberar, reassumir e finalizar o recolhimento funciona.
- [ ] Salvar outra correção que não mude os vereditos não cria um segundo recolhimento.

**Variação com balão comum:** faça a PI em um problema livre, entregue os dois e aplique +X.

- [ ] Há um *Retrieve balloon* para A (balão comum). A estrela de B fica intacta.

#### B5 — Assumido, em andamento, e assumido e liberado

Em um problema livre (use P6), faça a PP.

1. S-STAFF assume a estrela de A e **mantém**. Deixe o modal aberto.
2. Aplique +X e espere concluir.
3. Sem recarregar, S-STAFF tenta **Finish** no modal antigo.
4. Em um problema livre, repita a PP. S-STAFF assume a estrela de A, usa **Release** e só então
   você aplica +X.

**Esperado**
- [ ] Surge *Retrieve balloon*, tanto para a tarefa assumida quanto para a assumida e liberada.
- [ ] No passo 3, a ação é recusada, porque a tarefa foi retirada. Anote a mensagem exibida (pelo
  código, algo como *"This task has already been finished."* ou *"Task not found."*). Se for a
  primeira, avalie se ela confunde o staff. A tarefa **não** passa a constar como entregue.

#### B6 — AC → WA → AC: recolhimento ainda não assumido

Em um problema livre, faça a PP e entregue a estrela de A. Aplique +X e **não assuma** o
recolhimento. Aplique −X.

**Esperado**
- [ ] O recolhimento pendente desaparece.
- [ ] A entrega original de A **volta**, ainda *Finished*, sem nova entrega.
- [ ] Ela volta como estrela se A for de novo a primeira e não houver outra estrela ativa.
- [ ] B continua comum.

#### B7 — AC → WA → AC: recolhimento assumido ou concluído

Repita B6, mas entre as duas correções:

1. finalize o recolhimento; em uma segunda rodada,
2. apenas assuma o recolhimento (ou assuma e libere).

**Esperado**
- [ ] O recolhimento já finalizado continua no histórico.
- [ ] O recolhimento assumido **continua pendente e acionável**.
- [ ] Surge uma **nova** tarefa de entrega para A, estrela se A for a primeira.
- [ ] No caso 2, A fica com um recolhimento pendente e uma entrega nova ao mesmo tempo. Isso é
  intencional, mas avalie se o staff entende o que fazer.

#### B8 — ⚠️ Estrela sem transferência (D3 e D4), e ações durante o rejulgamento

**D3:** em um problema livre, crie o caso extra com **+X** antes de qualquer submissão. B envia
FRAGIL (WA). Depois A envia SOMA (AC, estrela). Aplique **−X**.

- [ ] ⚠️ B ganha um balão **comum**, A **mantém a estrela**, e o placar mostra a estrela em **B**.

**D4:** em um problema livre, A envia FRAGIL, B envia SOMA e A envia SOMA, nesta ordem. Aplique
**+X**.

- [ ] A não perde o balão, porque mantém um AC. Não há recolhimento. Isso está correto.
- [ ] ⚠️ A mantém a estrela, mas o placar mostra a estrela em **B**.

**Durante o pendente:** pare o autojudge, faça a correção que tira o AC de uma equipe com balão não
assumido e, **antes** de religar, entregue o balão. Em outro problema ou rodada, faça uma equipe
nova obter AC enquanto o rejulgamento está pendente.

- [ ] Enquanto está pendente, as tarefas existentes continuam iguais e **podem ser entregues**. Ao
  concluir, surge o recolhimento.
- [ ] Enquanto o problema está em rejulgamento, nenhum balão novo é criado. Os AC válidos ganham
  balão na conclusão.
- [ ] Avalie se a fila deveria avisar o staff de que o problema está em rejulgamento. Hoje ela não
  avisa.

> Se faltarem problemas livres, crie outros com os mesmos casos e soluções.

### 8.4 Balões com o placar congelado

Preparação em P8, **antes do congelamento**:

| Equipe | Submissões, nesta ordem | Estado da tarefa a deixar |
|---|---|---|
| A | FRAGIL | estrela **entregue** |
| B | SOMA | comum, não assumida |
| C | PRODUTO | nenhuma (WA) |

Prepare também um problema livre, aqui chamado `P8b`, com A enviando FRAGIL e a estrela **não
assumida**.

#### B9 — Revogação durante o congelamento

1. Aplique +X em P8 e em P8b.

**Esperado**
- [ ] P8: surge o *Retrieve balloon* de A. O congelamento **não** impede a revogação.
- [ ] P8b: a tarefa não assumida de A é removida.

#### B10 — Recuperação do AC durante o congelamento

1. **Sem assumir** o recolhimento de P8, aplique −X em P8 e em P8b.

**Esperado**
- [ ] P8: o recolhimento é cancelado e a estrela entregue de A é restaurada, mesmo congelado.
- [ ] ⚠️ P8b: A volta a ter AC, mas **não recebe tarefa nenhuma**. A tarefa foi apagada antes e o
  congelamento impede a criação. A equipe tem um AC anterior ao congelamento e fica sem o balão que
  ainda não tinha sido entregue. Decida se isso é aceitável.

#### B11 — Novo AC durante o congelamento

1. Aplique o FLIP em P8, de modo que C (PRODUTO, enviado antes do congelamento) passe a AC.
2. Envie uma solução correta nova em outro problema.

**Esperado**
- [ ] Nenhum balão novo é criado, nem para o AC rejulgado de uma submissão pré-congelamento.
- [ ] A e B perdem o AC. Quem tinha tarefa assumida ou entregue ganha recolhimento, e as não
  assumidas são removidas.
- [ ] O recolhimento pode ser assumido e finalizado.

> O #389 diz que um veredito que passa a AC "cria um balão como de costume", e o costume atual é não
> criar durante o congelamento.

### 8.5 Balões após o fim

#### B12 — Revogação e fila depois do fim

Antes do fim, deixe em problemas distintos, todos com FRAGIL:

1. uma tarefa de balão entregue;
2. uma assumida e não finalizada;
3. uma nunca assumida.

Depois do fim, espere o encerramento automático das tarefas e aplique +X em cada um.

**Esperado**
- [ ] Após o fim, as tarefas abertas são encerradas automaticamente. Nas entregas comuns não há ação
  manual (*Contest ended*).
- [ ] Casos 1 e 2: surge *Retrieve balloon*.
- [ ] Caso 3: a tarefa é removida, sem recolhimento, mesmo tendo sido encerrada automaticamente.
- [ ] O recolhimento **pode ser assumido, liberado e finalizado após o fim**, inclusive com o tempo
  limite de tarefas igual a 0.
- [ ] O encerramento automático **não** fecha o recolhimento.
- [ ] A página de tarefas continua se atualizando sozinha para o staff (contagem regressiva visível).
- [ ] Nenhuma entrega nova é criada depois do fim.

---

## 9. Verificações adicionais (opcionais)

- **Outros tipos de correção:** em problemas com checker ou validador interativo, publique uma
  nova revisão. Após o início, a revisão compilada só entra em vigor com **Publish compiled
  revision** e confirmação. O upload sozinho não deve rejulgar.
- **Fronteira do início:** abra o editor pouco antes do início e salve logo depois. A gravação deve
  ser recusada, pedindo recarga e confirmação, sem alterar os dados.
- **Mudança de limites:** um rejulgamento em lote por alteração de limite também deve aparecer no
  placar, no histórico e nos anúncios, e reiniciar as cerimônias.

---

## 10. Registro dos resultados

| Teste | Resultado (OK / Falhou / N.A.) | Observações |
|---|---|---|
| W0–W10 | | |
| A1–A4 | | |
| F1–F5 | | |
| E1–E3 | | |
| C0–C8 | | |
| B1–B12 | | |

Decisões a tomar:

1. ⚠️ Como a estrela deve ser transferida (D1–D4: testes B3, B4 e B8).
2. ⚠️ O balão perdido e não recuperável durante o congelamento (B10).
3. Se um AC criado por rejulgamento durante o congelamento deve gerar balão (B11).
4. Se rejulgamentos individuais ou sem mudança de veredito devem reiniciar a cerimônia (C4).
5. Se a fila de tarefas deve avisar que o problema está em rejulgamento (B8).

---

## 11. Observação: leia o issue #396 antes de usar este roteiro

[Issue #396](https://git.lobato.org:10880/dclobato/noca/issues/396): *Reconcile balloons after any
verdict change, and move the first-solve balloon.*

Este roteiro descreve o comportamento **anterior ao #396**. Antes de executá-lo, leia o issue e
verifique o que vai mudar. Se o #396 já estiver implementado na versão testada, vale o que está no
issue, e não os resultados esperados dos itens abaixo.

| Onde no roteiro | O que muda com o #396 |
|---|---|
| Seção 1 e testes B3, B4 e B8 (D1–D4) | A estrela passa a ser transferida. Os resultados marcados com ⚠️ viram defeito. Se B já tem balão comum, ele é recolhido (ou a entrega ainda não assumida é substituída) e a estrela é entregue. |
| W7 e W8 | Rejulgamento individual e override passam a ajustar os balões: recolhimento e troca de estrela. O mesmo vale para os rejulgamentos em lote. |
| B4, B5, B7 e B9, além das telas de tarefas e do relatório de eventos | Todo recolhimento precisa dizer se é da **estrela** ou do **balão comum**. |
| B9–B11 (placar congelado) | A estrela também é transferida, com as entregas necessárias, se o novo primeiro AC foi enviado **antes** do congelamento. Uma submissão posterior nunca causa a troca. |
| B12 (depois do fim) | **O resultado esperado se inverte.** Nenhuma tarefa de balão é criada, nem de recolhimento: quem está com balão, fica com balão. Um recolhimento ainda aberto no fim é encerrado automaticamente com as demais tarefas. |

Das decisões listadas na seção 10, o #396 resolve a **1** (transferência da estrela). As demais
continuam abertas, exceto pelo que a transferência da estrela alterar nos casos de congelamento.
