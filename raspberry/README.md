# Player Raspberry do TecnoHead Áudio Local

Este diretório prepara um Raspberry Pi 3B+ como uma zona local chamada **Áudio lavabo**.

O player usa:

- Raspberry Pi OS Lite 64-bit;
- mpv com playlist M3U local, gapless-audio e loop da fila;
- Shairport Sync compilado com AirPlay 2 e NQPTP;
- saída ALSA padrão configurada para o conector P2;
- agente Python sem dependências externas para baixar a biblioteca do App Home Assistant e expor estado/controles locais.

O modo padrão é `home_assistant`: a Pi não inicia a playlist por horário e aguarda o switch/botões publicados pelo Home Assistant via MQTT. Quando uma sessão AirPlay 2 começa, o agente pausa o player local para evitar disputa pelo dispositivo ALSA. Ao encerrar a sessão, a reprodução só é retomada automaticamente se o modo opcional `local_schedule` estiver habilitado.

## Imagem e segurança

O artefato final é uma imagem de cartão SD (.img.xz), não uma ISO de CD. O script de primeiro boot instala e compila os componentes AirPlay 2 na própria Pi. Isso torna a imagem reproduzível em Windows e evita publicar binários/segredos no GitHub, mas o primeiro boot precisa de rede e pode levar alguns minutos.

O Raspberry Pi OS Trixie atual usa cloud-init no primeiro boot. O build grava meta-data, network-config e user-data na partição boot, portanto o cartão pode ser gravado e ligado sem passar pelo assistente interativo: a Wi-Fi, o país regulatório, o IP estático e a instalação do player são aplicados automaticamente. O usuário local é tecnohead; se -UserPassword não for informado, a senha de console é a mesma senha Wi-Fi fornecida ao build, para manter a instalação sem interação. Altere-a depois com passwd.

O instalador também instala e habilita OpenSSH para diagnóstico na LAN. A porta 22 não é exposta pela Internet; restrinja-a no roteador/firewall se a rede tiver outros usuários.

O Raspberry usa o watchdog de hardware já fornecido pelo systemd e instala um watchdog de conectividade separado. Quando a URL do servidor/playlist estiver configurada, ele testa essa URL a cada cinco minutos; somente após seis falhas consecutivas (aproximadamente 30 minutos) solicita reboot, com intervalo mínimo de seis horas entre reboots automáticos. Se a URL ainda estiver vazia, nenhuma reinicialização é provocada por conectividade. Um timer independente reinicia o equipamento diariamente às 03:00 em `America/Sao_Paulo`.

O player local não precisa de uma conexão MQTT própria: o App Home Assistant publica as entidades MQTT Discovery e faz a ponte autenticada para a API HTTP da Pi. Depois de mostrar a URL privada da playlist no App, configure a Pi em modo inicial e informe o token de controle na seção **Player Áudio lavabo** do App. A partir daí, `switch.turn_on` inicia a fila, os botões comandam o mpv e o botão de sincronização atualiza a biblioteca local.

O build-image.ps1 recebe as senhas somente por parâmetros locais e escreve os segredos dentro do artefato ignorado em raspberry/artifacts/. Eles não aparecem no código, nos logs de build, nos testes nem no GitHub.

## Preparação local

Na raiz do repositório, execute:

    Set-Location .\raspberry
    .\build-image.ps1 -WifiSsid 'NOME_DA_REDE' -WifiPassword (Read-Host 'Senha Wi-Fi' -AsSecureString) -UserPassword (Read-Host 'Senha do usuário' -AsSecureString) -IpAddress '192.168.0.135' -PrefixLength 23 -Gateway '192.168.0.1' -DisplayName 'Áudio lavabo'

Se não quiser informar uma segunda senha, omita -UserPassword: nesse caso o usuário tecnohead usará a senha Wi-Fi.

O script baixa a imagem oficial e valida SHA-256 antes de montar o bundle. Por segurança, a URL/token da playlist do Home Assistant não é embutida por padrão. Depois que a Pi estiver ligada, a página local do agente mostra o token de controle somente durante a configuração inicial; use-o para enviar a URL administrativa da playlist em POST /api/config.

No App Home Assistant, a URL de origem deve ser a playlist LAN http://<host-do-HA>:18198/playlist.m3u8. A rota administrativa privada /api/raspberry/source fornece a URL completa com o token quando o App estiver atualizado; esse endereço não deve ser publicado nem colocado em documentação.

## Validação física pendente

Sem o cartão gravado em uma Pi 3B+ não é possível comprovar boot, associação ao SSID, endereço 192.168.0.135, descoberta AirPlay no iPhone, saída P2 ou transição sem cortes. Esses itens devem ser registrados depois da primeira ligação com evidência de systemctl, ip addr, aplay -l, curl /health e um teste audível.
