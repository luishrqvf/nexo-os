---
name: criar-skill
description: 'Quando o usuário pedir para o sistema "aprender", "lembrar como faz" ou transformar algo que acabou de ser feito em rotina.'
status: active
created_by: system
permissions: {}
---
1. Reconstrua o procedimento a partir da conversa: entradas, pastas, ferramentas usadas, formato do resultado e critérios de decisão.
2. Escolha um nome curto com hífens (ex.: fechar-caixa, relatorio-semanal).
3. Escreva a descrição como "quando usar" em uma linha.
4. Escreva instruções numeradas e concretas, que funcionem sem esta conversa.
5. Se a rotina precisar de ações que normalmente pedem aprovação (fs_write, fs_move, shell_run), liste-as em permissions com "allow" apenas se forem essenciais.
6. Chame skill_create e avise o usuário que a skill está aguardando aprovação em Skills.
7. Se o usuário quiser que rode sozinha, sugira um agendamento (schedule_create).
