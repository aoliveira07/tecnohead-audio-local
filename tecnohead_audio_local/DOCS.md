# Documentação operacional

As instruções verificadas e as limitações estão em:

- `../docs/ARCHITECTURE.md` — componentes, persistência, Ingress e stream LAN;
- `../docs/TEST_PLAN.md` — testes automatizados, empacotamento e homologação física;
- `../docs/OPERATIONS.md` — instalação, atualização, backup, restore e rollback;
- `../docs/LINKPLAY.md` — comandos usados, hipótese de firmware e pendências.

O App segue o padrão TecnoHead de UI local, persistência atômica, redaction e documentação de evidência. A resposta de uma API simulada nunca é tratada como teste físico.

O acesso à playlist usa a página/embed público e não exige credenciais do Spotify. A senha opcional do broker MQTT é enviada pelo painel ao endpoint write-only `/api/mqtt/credentials`, armazenada em `/data/config.json` com modo 0600 e retornada apenas como estado configurado. O App publica por MQTT Discovery o botão `Sincronizar músicas` e escuta `tecnohead/audio_local/sync/set` por padrão.

O Raspberry Áudio lavabo é exposto sem HACS como um dispositivo MQTT agrupado: switch da playlist, botões de reprodução/sincronização, volume e sensores de estado. A ponte usa o token write-only salvo em `/api/raspberry/credentials` para chamar a API HTTP local da Pi. O modo inicial da Pi é `home_assistant`, portanto o Home Assistant decide quando a playlist deve tocar; a janela fixa de horário fica reservada ao supervisor LinkPlay dos AudioCast.

O modo de reprodução padrão é `individual`: a mesma M3U é enviada diretamente a cada AudioCast, com volume efetivo por zona. `group` permanece disponível para redes em que o transporte multiroom WMRM esteja estável.

