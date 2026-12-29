# Archivio spese AGESCI via Telegram

Progetto per un bot Telegram privato: riceve una foto o un PDF, corregge e analizza la ricevuta con un modello visivo locale, raccoglie i dati e conserva il file sul NAS. Le opzioni per la registrazione AGESCI vengono lette dal portale e mostrate nel bot.

## Stato attuale

Il bot, l'analisi locale, l'archivio, SQLite, la coda dei ritentativi e il client Playwright hanno test automatici. Il client segue l'ordine del portale: anno scout ricavato dalla data, Tesoriere di gruppo, Prima Nota, poi le scelte dinamiche. Il salvataggio reale da CSV è stato completato e verificato sul portale il 27 ottobre 2026.

È disponibile anche `bilancio/csv_import.py` per importare CSV con classificazioni AGESCI. L'import completato comprendeva 112 movimenti: 80 entrate e 32 uscite. Due uscite già presenti sono state escluse dal nuovo invio; le altre 110 sono state elaborate e verificate nel registro. Due timeout di autenticazione hanno interrotto i primi blocchi, poi ripresi senza reinviare le righe già verificate. Il verificatore riconosce l'unità `Gruppo G1` anche quando il registro la mostra come `G1`.

Il comportamento predefinito è **REALE** (`DRY_RUN=false`): dopo l'ultima scelta contabile il bot mostra il **riepilogo finale** con **✅ Accetta** e **✏️ Modifica**: solo «Accetta» salva e verifica l'operazione nel portale, con la nota eventualmente aggiunta da «Modifica» (dal 31 ottobre 2026 sostituisce il salvataggio immediato dopo la nota). Vale per scontrini, `/entrata` e `/manual`; quest'ultimo permette entrate e uscite senza ricevuta. Per non salvare, l'amministratore deve scegliere esplicitamente **Amministrazione → Attiva modalità prova**. Sul NAS le nuove ricevute vengono conservate nella cartella `Scontrini` dell'Archivio condiviso AGESCI e sincronizzate con OneDrive; i capi autenticati al sito possono consultarle. Non vengono allegate alla registrazione nel portale contabile né pubblicate nelle pagine pubbliche. Le ricevute già archiviate restano nella cartella locale precedente e non vengono spostate automaticamente. L'importatore CSV mantiene le proprie protezioni: simulazione predefinita, `--apply`, conteggio e conferma digitata per gli import reali.

La modalità scelta dall'amministratore vale per tutti i nuovi inserimenti, fino alla disattivazione, anche dopo un riavvio. È conservata nel database e prevale su `DRY_RUN`; in assenza di una scelta usa il valore di `.env`, ora reale per impostazione predefinita. Ogni operazione conserva la modalità iniziale, anche nei ritentativi; le vecchie code senza modalità registrata vengono riprovate solo in simulazione, per non trasformare vecchie prove in inserimenti reali. Sul NAS il percorso dell'archivio AGESCI usa `AGESCI_RECEIPTS_HOST_DIR` e il gruppo `AGESCI_FILES_GID`, che deve coincidere con `NAS_FILES_GID` del sito; senza questi valori resta attivo l'archivio locale `scontrini`.

L'analisi delle ricevute usa OCR locale e Gemini. Se l'analisi non riesce, il bot mantiene il file temporaneo e chiede i campi manualmente.

Quando mostra il riepilogo iniziale dei dati, il bot invia anche **la ricevuta originale** nella chat, per confrontare immagine e valori. Nel riepilogo finale non la rimanda: la trovi già nel messaggio precedente. I pulsanti e il progresso di salvataggio restano sul riepilogo testuale. Per i PDF rimanda il documento originale da aprire; se Telegram rifiuta una foto, prova ad allegarla come file senza cambiarla. Non esegue un'altra analisi AI e non crea copie nell'archivio per questa anteprima. Non rimanda la ricevuta ad ogni correzione dello stesso riepilogo; l'invio riuscito è ricordato nel database. Entrate e inserimenti manuali senza file restano solo testuali. Se non riesce a mostrare la ricevuta, avvisa e lascia disponibili i dati da controllare, senza registrare nulla.

Prima di OCR e Gemini, il bot corregge l'orientamento della foto, cerca il bordo dello scontrino, ritaglia lo sfondo e corregge la prospettiva, poi migliora il contrasto. Riconosce anche documenti più piccoli nell'inquadratura (almeno circa il 5% della foto) e gestisce gli angoli diagonali senza deformazioni dovute a punti duplicati. Se non trova un bordo adatto conserva l'inquadratura intera. È una correzione automatica, non una garanzia: altri oggetti rettangolari possono essere confusi con il documento, e testo sfocato, coperto o fuori dalla foto non viene recuperato. Fotografa un solo scontrino, intero e ben illuminato, su uno sfondo uniforme. Nell'archivio resta il file originale; solo la copia per l'analisi viene corretta.

Per ora vengono conservate **entrambe le versioni**, quando la ricevuta viene archiviata al salvataggio: l'originale resta il documento principale in `scontrini/AAAA/MM/`, mentre le copie corrette PNG sono nella sottocartella `corrette`, con il nome dell'originale seguito da `_pagina_01.png`. Per i PDF c'è un PNG per pagina. La correzione viene rigenerata localmente con la stessa preparazione usata dall'analisi, anche nei ritentativi, senza altre richieste a Gemini. Non è ancora presente una scelta per conservare soltanto una versione. Se la preparazione o la scrittura delle copie fallisce, l'originale resta conservato e l'amministratore riceve un avviso; l'operazione prosegue. Le copie occupano spazio aggiuntivo. Annullare prima dell'archiviazione non crea copie permanenti.

## Componenti

- `bot/`: comandi Telegram, accesso autorizzato, inserimenti e ritentativi. I testi e le etichette sono centralizzati in [`bot/messages.py`](bot/messages.py); gli esempi sono nel [catalogo dei messaggi](docs/PREVIEW_MESSAGGI_TELEGRAM.md).
- `vision/`: correzione locale dell'immagine, OCR, schema dei dati e client Gemini.
- `storage/`: conservazione temporanea e archivio permanente delle ricevute.
- `db/`: spese, stati, duplicati e coda SQLite.
- `bilancio/`: interfaccia e client Playwright; selettori osservati e opzioni lette dinamicamente dal portale.
- `Dockerfile` e `docker-compose.yml`: esecuzione prevista su Synology.
- `docs/GUIDA_SYNOLOGY.md`: istruzioni per preparare il NAS.
- `docs/CONTESTO_PROGETTO.md`: decisioni e stato dettagliato del lavoro.
- `aggiorna.sh`: aggiornamento sul NAS da un pacchetto estratto separatamente, senza sostituire credenziali o dati; procedura nella sezione 15 della guida Synology.
- `scarica.sh`: download e deploy dal ramo Git `deploy` su comando dell'utente. Prima configurazione in [Deploy Git sul Synology](docs/DEPLOY_GIT_SYNOLOGY.md).
- `automatico.sh`: per l'Utilità di pianificazione DSM. L'attività in modalità `controlla`, ogni 10 minuti, verifica il ramo Git `deploy` senza installare autonomamente. Il bot avvisa soltanto l'amministratore quando trova una versione nuova, con un pulsante per aggiornare dopo conferma; procedura nella sezione 8 della stessa guida. Versione attiva e disponibile si consultano in **Amministrazione → Versione e aggiornamenti**.

## Agenti AI in VS Code

Il punto di contatto e **Manager**: mantiene la visione del progetto, assegna incarichi circoscritti agli specialisti e verifica il risultato complessivo. Le definizioni sono in [`.github/agents/`](.github/agents/).

| Agente | Responsabilita |
| --- | --- |
| [Manager](.github/agents/manager.agent.md) | Dialogo con te, contesto, coordinamento e verifica finale. |
| [Sviluppo bot e archivio](.github/agents/bot-python.agent.md) | Telegram, accessi, archivio, database, coda, integrazione e deploy generale. |
| [Automazione portale AGESCI](.github/agents/agesci-portal.agent.md) | Client del portale, Playwright, selettori, CSV e verifica delle registrazioni. |
| [AI locale Ollama](.github/agents/ollama-ai.agent.md) | Analisi ricevute (OCR+Gemini), prompt, immagini/PDF, errori e prestazioni. |
| [Doctor agenti](.github/agents/doctor.agent.md) | Coerenza di agenti e istruzioni, documentazione collegata, ripetizioni, riferimenti obsoleti e pulizia sicura. |

Sul PC, in VS Code:

1. Apri la chat del progetto.
2. Seleziona **Manager** nel selettore degli agenti. Se non compare, ricarica la finestra di VS Code e controlla di avere aperto questa cartella di progetto.
3. Scrivi la richiesta normalmente: il Manager usa gli specialisti quando servono e raccoglie i risultati nella stessa conversazione.
4. Per un controllo di manutenzione, chiedi per esempio: «Fai controllare al Doctor gli agenti e la documentazione: correggi i riferimenti errati e segnalami duplicazioni e incongruenze».

Gli agenti non fissano un modello nel proprio file: usano la scelta predefinita risolta da Copilot. Il precedente valore letterale `Auto (copilot)` veniva rifiutato dal runtime di questa chat. Gli specialisti sono configurati come sottoagenti e non compaiono nel selettore principale. Non occorre passare manualmente da uno all'altro. La scelta iniziale del Manager va fatta in VS Code: questi file non cambiano automaticamente l'agente di una chat gia aperta. La delega richiede che la versione e la modalita di chat in uso supportino i sottoagenti personalizzati.

Se compare ancora `Model 'Auto (copilot)' is not available` dopo la correzione:

1. Salva i file del progetto.
2. Premi `Ctrl+Shift+P` in VS Code e scegli **Developer: Reload Window**.
3. Apri una nuova chat del progetto, seleziona **Manager** e un modello effettivamente disponibile nel selettore di Copilot.
4. Prova a chiedere una risposta breve allo specialista Ollama, senza avviare il bot. La validazione dei file non basta a confermare che il sottoagente sia partito.

Se la delega fallisce, il Manager deve spiegare una sola volta la causa osservata e il rimedio, poi continuare direttamente senza ripetere lo stesso avviso a ogni incarico.

Il Doctor lavora su richiesta o quando il Manager rileva incoerenze rilevanti: non e un controllo periodico in sottofondo. Corregge gli errori documentali sicuri nel perimetro richiesto, ma prima di cancellare file o sezioni sostanziali, rimuovere agenti o cambiare responsabilita presenta una proposta e richiede conferma. Non pulisce ricevute, database, log, diagnostica o backup. Le regole comuni restano nelle [istruzioni condivise](.github/copilot-instructions.md); decisioni e stato verificato restano nel [contesto del progetto](docs/CONTESTO_PROGETTO.md).

## Configurazione privata

1. Crea `.env` copiando `.env.example`.
2. Inserisci lì token, ID autorizzati e credenziali: non inviarli in chat e non inserirli in GitHub.
3. Inserisci `GEMINI_API_KEY` e, se vuoi, `GEMINI_MODEL` (default `gemini-1.5-flash`).
4. Per l'uso normale lascia `DRY_RUN=false`; per una prova imposta esplicitamente `DRY_RUN=true` e verifica che Telegram mostri **Modalità PROVA**. Una scelta salvata nel menu Amministrazione prevale su questa variabile.
5. Se devi registrare operazioni oltre 10.000 euro, aggiungi `MAX_AMOUNT_EUR` con il nuovo limite, scritto con sole cifre: per esempio `MAX_AMOUNT_EUR=25000`. Senza questa riga il limite è 10.000 euro.

Il file `.env`, le ricevute e il database sono esclusi sia da Git sia dal contesto di creazione dell'immagine Docker.

## Prova locale sul PC

Per provare OCR+Gemini sul PC:

1. Crea l'ambiente Python e installa i pacchetti, se non l'hai già fatto:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

2. Avvia il bot dalla stessa finestra di PowerShell. Questi valori valgono solo per questa prova e non modificano `.env`:

```powershell
$env:GEMINI_API_KEY = "inserisci-qui-la-chiave"
$env:GEMINI_MODEL = "gemini-1.5-flash"
$env:GEMINI_TIMEOUT_SECONDS = "600"
$env:DATA_PATH = "$PWD\data-local"
$env:STORAGE_PATH = "$PWD\scontrini-local"
$env:PLAYWRIGHT_BROWSER_CHANNEL = "chrome"
$env:DRY_RUN = "true"
.\.venv\Scripts\python.exe -m bot.main
```

Il bot legge token e ID dal file `.env`; non inviare quel file o le sue credenziali in chat. La prova salva database, registri e diagnostica in `data-local`, e le ricevute in `scontrini-local`, cartelle escluse da Git. Per fermare il bot, torna alla finestra PowerShell e premi `Ctrl+C`.

### Inserimento manuale e scontrini non leggibili

Per un'entrata senza ricevuta, qualunque utente autorizzato può premere **💰 Nuova entrata** nel menu principale (oppure scrivere `/entrata`):

1. Scrivi la **descrizione** dell'operazione come normale messaggio, in massimo 150 caratteri.
2. Scrivi la **data**, giorno-mese-anno: valgono `29-10-2026`, `29/10/2026`, `29.10.26`, `2 3 26` o `2-3-26` (anno `26` = `2026`). Resta accettato anche il formato ISO.
3. Scrivi l'**importo**, ad esempio `12,50`: viene arrotondato ai centesimi e deve essere tra 0,01 € e 10.000 €. Un dato non valido viene richiesto di nuovo, senza cancellare alcuna risposta.
4. Scegli cassa e tipologia: la direzione è già Entrata.
5. Nel **riepilogo finale** premi **✅ Accetta** per salvare, oppure **✏️ Modifica** per cambiare data, importo, descrizione, cassa, tipologia o **nota** (massimo 150 caratteri, come nel portale, scritta come testo). Ogni modifica torna al riepilogo finale e non salva nulla finché non premi «Accetta». Per una prova senza salvataggio attiva prima **Modalità PROVA** da Amministrazione.
6. **Quello stesso messaggio** su cui premi «Accetta» mostra «Sto inserendo…» mantenendo il riepilogo, poi l'esito e i dati; i pulsanti spariscono.

Per inserire a mano un'entrata **o un'uscita senza ricevuta**, l'amministratore può aprire **⚙️ Amministrazione** e premere **✍️ Inserisci a mano** (oppure scrivere `/manual`):

1. Scrivi descrizione, data e importo nei tre passaggi testuali; non vengono proposti importi di prova.
2. Scegli cassa, **Entrata** o **Uscita**, poi la tipologia. Nel riepilogo finale premi **✅ Accetta**, oppure **✏️ Modifica** (qui c'è anche **↔️ Entrata/Uscita**).
3. Attendi l'esito verificato. Se la modalità prova era attiva all'inizio, non viene salvato nulla nel portale.

Non ci sono modulo, calendario o tastierino: si usano normali messaggi separati e le risposte restano in chat. Sticker, audio, video e file diversi da foto o PDF restano non supportati e vengono eliminati come prima.

Se Telegram non permette di modificare il riepilogo (ad esempio perché è stato eliminato), il bot registra l'errore e usa un messaggio sostitutivo solo quando necessario. Se fallisce anche l'invio sostitutivo, nota, dati, esito e riferimento restano nel database locale; non viene ripetuta la registrazione solo per un problema di notifica. Il recapito di quell'esito non viene ritentato automaticamente: chiedi all'amministratore di controllare **Ultime operazioni** e i log locali prima di reinserire.

Il vecchio `/testspesa` è stato rimosso per non confondere una prova con un inserimento reale: usa **Inserisci a mano** e scegli la modalità desiderata in Amministrazione.

Inviando una foto o un PDF, invece, la direzione è già **Uscita**. Il bot prova prima un OCR locale e poi Gemini. I valori letti (descrizione, data, importo) sono mostrati **tutti insieme** in un solo messaggio: premi **✅ Conferma** se sono giusti, oppure **📅 Data**, **💶 Importo** o **✏️ Descrizione** per scrivere la correzione e tornare a quel riepilogo. Se un valore non è stato letto, il bot chiede come testo **solo quelli mancanti**. Nessun dato passa alla cassa senza la tua conferma. Dopo cassa e tipologia il riepilogo finale salva solo con **✅ Accetta**; **✏️ Modifica** permette di cambiare dati, cassa, tipologia o nota. Cambiare cassa richiede di scegliere di nuovo la tipologia; una data in un altro anno scout richiede di nuovo cassa e tipologia. Unità e categoria del portale non sono modificabili: si usa l'unità predefinita della cassa. Se l'analisi fallisce, anche per timeout, ricevi un avviso e compili gli stessi tre campi a mano, poi scegli cassa e tipologia senza dover selezionare di nuovo Uscita. File e stato per il recupero manuale vengono conservati prima di avviare l'AI. L'attesa totale dell'analisi è limitata da `GEMINI_TIMEOUT_SECONDS` (oppure `LOCAL_VISION_TIMEOUT_SECONDS` per compatibilità). Il file resta temporaneamente sul NAS: compare nell'archivio `scontrini` quando avvii il salvataggio, con i dati e la cassa scelti. `/annulla` elimina la copia temporanea, non le ricevute già archiviate. La compilazione a mano mantiene la modalità con cui hai inviato la ricevuta. Questo percorso è disponibile agli stessi utenti autorizzati che possono inviare scontrini, anche se Gemini non è configurato. Fuori dal percorso manuale dell'amministratore, un'uscita senza file resta bloccata, anche nei ritentativi della coda.

Puoi inviare **più scontrini di seguito**, come album o come foto singole, anche mentre ne stai controllando un altro. Ogni foto è uno scontrino diverso.

1. Invia le foto. Il bot risponde subito e le mette in coda; per un album manda un solo avviso.
2. Controlla il primo scontrino. Intanto il bot legge già quello successivo.
3. Premi **✅ Accetta** oppure **Annulla**: il bot passa da solo allo scontrino seguente e ti dice quanti ne restano.
4. Per togliere quelli non ancora aperti premi **☰ Altro → ⏳ Operazioni in attesa → 🗑️ Togli gli scontrini in coda**. Lo scontrino che stai controllando non cambia.

La coda resta salvata anche se il bot si riavvia. Se Telegram non consegna un file, il bot lo tiene in coda e riprova da solo finché la rete torna. Se invece il file non è utilizzabile, ti avvisa, lo toglie dalla coda e passa al successivo.

### Attesa dell'analisi immagini

Il bot propone solo dati validati, da confermare prima della registrazione. Un nome del negozio troppo lungo viene accorciato a 150 caratteri, senza caratteri invisibili: il testo che vedi nel riepilogo è esattamente quello inviato al portale. Durante l'attesa aggiorna lo stesso messaggio ogni 30 secondi con una frase breve: prepara la foto, legge il testo e completa i dati. Non mostra nomi dei modelli, quote, frammenti della ricevuta o dettagli interni. Se la lettura è parziale, conserva i dati affidabili e chiede solo i campi mancanti.

Il limite predefinito è **600 secondi (10 minuti)** per l'analisi, compresa la preparazione dell'immagine. Se scade o la risposta si interrompe, il file resta conservato e il bot chiede i dati a mano. `/start` e l'aiuto restano disponibili durante l'attesa.

Per un NAS già configurato:

1. Controlla localmente il valore `GEMINI_TIMEOUT_SECONDS` nella configurazione privata, senza condividerla.
2. Se contiene ancora `180` e vuoi attendere fino a 10 minuti, portalo a `600`.
3. Dalla cartella attiva sul NAS ricrea il bot con `sudo docker compose up -d --force-recreate bot`, quando nessuno sta inserendo un'operazione.

L'aggiornamento del programma non riscrive la configurazione privata: un valore esplicito di `180` continua quindi a valere. Gli errori Telegram nell'aggiornare il messaggio vengono registrati senza interrompere l'analisi.

### Catena Gemini e avvisi di quota

1. Mantieni la chiave privata già presente in `.env`, senza condividerla.
2. Per abilitare tutti gli otto modelli, aggiungi queste impostazioni:

```dotenv
GEMINI_MODELS=gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-2.5-flash-lite,gemini-3.8-flash,gemini-3.6-flash,gemini-2.5-flash,gemini-3.1-pro-preview,gemini-2.5-pro
GEMINI_RPM_LIMITS=30,30,30,10,10,15,2,2
GEMINI_RPD_LIMITS=1500,1500,1500,1500,1500,1500,50,50
GEMINI_QUOTA_WARN_PERCENT=80
GEMINI_TIMEOUT_SECONDS=600
```

3. Verifica nel tuo AI Studio disponibilità e quote effettive. I nomi e i limiti sono quelli forniti dall'utente, non un catalogo Google verificato; per i limiti indicati come intervallo si usa il valore prudente (10 per i Flash 3.x, 2 per i Pro). Ogni posizione nelle due liste dei limiti corrisponde alla stessa posizione nella lista dei modelli. L'ordine è Lite → Flash → Pro, non una graduatoria misurata di prestazioni.
4. Installa la versione aggiornata, poi ricrea il bot sul NAS quando non ci sono inserimenti in corso: `sudo docker compose up -d --force-recreate bot`. Il solo riavvio non ricarica la configurazione.

`GEMINI_MODELS` prevale su `GEMINI_MODEL`, che puoi mantenere per tornare al singolo modello. Per disabilitare la catena svuota anche `GEMINI_RPM_LIMITS` e `GEMINI_RPD_LIMITS`. La modalità singolo modello conserva il comportamento precedente, senza il nuovo contatore delle quote.

Il bot prepara immagini e OCR una sola volta; tutti i tentativi condividono il timeout totale. Passa al successivo per letture incomplete, non valide o con affidabilità sotto 0,7, risposte non utilizzabili, modelli assenti (404), quote (429) o errori del servizio. Si ferma alla prima lettura completa e affidabile. Errori di chiave, richiesta (400), connessione e timeout non avviano altre richieste inutili. I tentativi e le quote non generano messaggi separati in chat; nessuna registrazione avviene senza «Accetta».

Le prenotazioni atomiche delle richieste e le attese sono persistite in `DATA_PATH/gemini.sqlite3`: il riavvio non azzera il conteggio. Si conta anche un tentativo fallito, in modo prudente. Avviso al superamento della soglia configurata (80%), non ad ogni richiesta. Il minuto è una finestra mobile di 60 secondi; il giorno del contatore riparte a mezzanotte `America/Los_Angeles`, anche con ora legale. Le attese sono mostrate nell'ora configurata del bot.

**Sono contatori del solo bot**, non il saldo ufficiale di Google: non vedono AI Studio, altri programmi, quote condivise tra modelli o token al minuto. I limiti impostati non garantiscono il piano gratuito. Su 429 il bot rispetta `Retry-After`/`RetryInfo` se disponibili e mostra quando Google suggerisce di riprovare, senza promettere il ripristino di tutte le quote. Se Google non comunica l'attesa, lo dice e sospende quel modello fino al prossimo giorno del contatore, come precauzione: **non è un reset remoto confermato**. Un modello bloccato viene saltato; se tutti sono bloccati puoi completare la ricevuta manualmente senza altre chiamate AI.

L'amministratore può consultare **Amministrazione → 📊 Stato API** oppure `/apistatus`: per ogni modello configurato mostra richieste e limiti del minuto e del giorno, percentuali, eventuale attesa locale e sospensione dopo una quota Google. Mostra anche la soglia di avviso e il prossimo giorno del contatore nell'ora del bot. La lettura usa solo SQLite, non chiama Google, non consuma richieste e non modifica la ricevuta in corso. «Disponibile» significa solo che il contatore locale non blocca il modello, non una verifica di Google. Se Gemini non è configurato o è in modalità singolo modello, lo indica senza inventare un consumo zero; un errore di lettura viene segnalato esplicitamente. Chiave e dati delle ricevute non compaiono.

Nel menu Amministrazione resta **Versione e aggiornamenti**; **Installa aggiornamento** è dentro quella schermata, senza un secondo pulsante duplicato nel menu. Restano il comando `/aggiorna`, la conferma prima dell'installazione e il pulsante nelle notifiche di nuova versione.

Il menu fisso in basso occupa **solo due righe**: Nuovo scontrino / Nuova entrata e Riepilogo / ☰ Altro. Il resto si apre con **☰ Altro**, con pulsanti dentro il messaggio che non coprono la chat. La disposizione è consultabile nelle [anteprime](docs/PREVIEW_MESSAGGI_TELEGRAM.md).

**Annulla operazione** compare in **☰ Altro** solo se c'è un inserimento in corso. Durante la lettura di uno scontrino puoi annullare anche dal messaggio di avanzamento. Restano il comando `/annulla` e i pulsanti «Annulla» nei messaggi dell'inserimento.

### Menu e opzioni contabili

Per usare il bot non occorre ricordare i comandi:

1. Su Telegram premi **Avvia**, oppure invia `/start`. Compare il menu in basso. Dopo l'aggiornamento il bot sostituisce da solo il vecchio menu grande, al tuo primo messaggio o pulsante.
2. Premi **📷 Nuovo scontrino**, **💰 Nuova entrata** o **📊 Riepilogo**. Il pulsante premuto compare in chat come un tuo messaggio: è il funzionamento normale di Telegram.
3. Premi **☰ Altro** per **📋 Ultime operazioni**, **⏳ Operazioni in attesa**, **❓ Aiuto** e **⌨️ Nascondi tastiera**. Se sei amministratore trovi anche **⚙️ Amministrazione**, protetta dai permessi.
4. Premi **⬅️ Indietro** per tornare alla schermata precedente. Cambiare menu non cancella un inserimento aperto.
5. Per interrompere un inserimento premi **Annulla** nel suo messaggio, oppure **☰ Altro → ✖️ Annulla operazione**.
6. Per chiudere il menu in basso usa l'icona accanto al campo del messaggio; la stessa icona lo riapre. Se hai premuto **⌨️ Nascondi tastiera**, invia `/start` per riaverlo.

In **Amministrazione** trovi modalità prova, verifica del collegamento, aggiornamento casse e tipologie, versione e aggiornamenti del bot, pulizia della cronologia. **Attiva modalità prova** disabilita i salvataggi nel portale per tutti i nuovi inserimenti; **Torna ai salvataggi reali** ripristina il funzionamento normale. Installazione degli aggiornamenti e pulizia mantengono le proprie conferme. Versione attiva e disponibile si consultano da **Versione e aggiornamenti**.

Le schermate del menu, l'aiuto e l'invio di nuove foto rispondono anche durante l'analisi AI o le attese del portale. Le attese di una persona non bloccano le altre. Se stai già salvando un dato e ne invii un altro, il bot ti avvisa subito che sta lavorando e non considera il secondo messaggio: ripetilo appena ha finito. Restano possibili i normali tempi di risposta della rete Telegram. I comandi scritti rimangono disponibili, compresi `/help`, `/manual` e `/entrata`.

### Avvisi Git ogni 10 minuti

L'attività DSM **Bilancio - controllo aggiornamenti**, in modalità `controlla` ogni 10 minuti, interroga Git con la chiave di sola lettura già presente sul NAS. Non serve inserire credenziali Git nel bot. Il bot legge l'esito dal volume persistente ogni minuto e invia un messaggio privato solo a `ADMIN_USER_ID` se trova una versione diversa da quella attiva.

1. Quando ricevi **È disponibile una nuova versione del bot**, premi **🔄 Installa aggiornamento**, oppure invia `/aggiorna`.
2. Controlla che nessuno stia registrando una spesa e premi **Sì, installa** solo se vuoi procedere. Aprire l'avviso non installa nulla.
3. La richiesta viene eseguita al successivo controllo NAS, normalmente entro 10 minuti. Funziona anche in modalità reale, senza cambiare la modalità degli inserimenti.
4. Lo stesso messaggio della richiesta si aggiorna da solo:
   - **Inizio l'aggiornamento** quando il NAS inizia a scaricare da Git;
   - **Installo** mentre prepara la nuova versione, con il bot ancora attivo;
   - **Riavvio il bot** subito prima del riavvio: il NAS aspetta fino a 30 secondi che il bot abbia mostrato questo messaggio;
   - infine l'esito, ad esempio **Aggiornamento installato**. Il bot controlla l'avanzamento ogni 3 secondi.

   Consulta poi **Versione e aggiornamenti** per verificare la versione attiva.

Una versione già annunciata non viene notificata di nuovo a ogni controllo o dopo un riavvio: il codice dell'ultima versione notificata è conservato sul volume dati. Se Telegram non riceve il messaggio, il bot ritenta alla lettura successiva. Un controllo Git fallito non genera avvisi di novità usando il risultato vecchio rimasto in cache; l'errore resta visibile nella schermata della versione.

L'attività ogni 10 minuti è stata confermata dall'utente; la sua esecuzione effettiva non è verificabile dai test locali. Per prepararla o controllarla segui la [sezione 8 della guida NAS](docs/DEPLOY_GIT_SYNOLOGY.md#82-in-dsm-attività-di-controllo-ogni-10-minuti). Per installare **solo dopo conferma**, lascia disattivata l'eventuale attività separata di installazione programmata descritta nella sezione 8.4.

### Opzioni contabili dinamiche

Le casse e le tipologie `Voci Scout` vengono lette dal portale in sottofondo circa 10 secondi dopo l'avvio del bot e di nuovo ogni notte alle 02:30 UTC. Restano in memoria per 26 ore, così durante la giornata i menu si aprono senza attendere il browser. La cache distingue anno scout, cassa, entrata/uscita, voce, tipologia e unità, così non mescola elenchi dipendenti. Se scegli un menu mentre la lettura iniziale è ancora in corso, il bot mostra un messaggio di attesa e completa la scelta appena possibile. Usa `/aggiornaopzioni` (amministratore) per rileggere subito casse e tipologie: al termine il bot ti scrive quante casse ha letto e quante tipologie di entrata e di uscita ha trovato per ciascuna. Il salvataggio e la verifica nel portale restano sempre operazioni reali di browser, anche quando i menu provengono dalla cache.

Nel passaggio delle tipologie il bot mostra prima le 6 più usate per quella cassa e direzione; in fondo c'è il pulsante **➕ Mostra altre** con quelle mancanti. All'inizio, quando non ci sono ancora spese registrate, mostra le prime 6 nell'ordine del portale.

I percorsi manuali usano `Voci Scout` e le tipologie disponibili per cassa e direzione. Impostano l'unità predefinita associata alla cassa; se il portale non offre alcuna unità («No results»), lasciano l'unità vuota e non la mostrano nel riepilogo. La categoria resta vuota.

- `/manual` e `/entrata` salvano davvero per impostazione predefinita; rispettano la modalità prova come gli scontrini.
- Usa `/annulla` o il pulsante **Annulla** prima di scrivere o saltare la nota per interrompere senza salvare.
- Se il salvataggio non viene verificato, il bot non riprova da solo: controlla nel portale e ripeti `/manual` o `/entrata` solo se l'operazione non c'è.
- Durante le operazioni lente compare un messaggio di attesa e i pulsanti spariscono. Se tocchi di nuovo un pulsante vecchio, il bot lo ignora e mostra «Questo pulsante non è più attivo».
- Se il portale non risponde mentre il bot legge casse o tipologie, i dati manuali restano conservati: premi **✅ Va bene** per riprovare oppure **Annulla**. Per uno scontrino, il file resta salvato e il bot propone **✅ Conferma** per riprovare oppure **Annulla**. Se il problema avviene durante una modifica dal riepilogo finale, il bot torna al riepilogo con le scelte precedenti.
- Un nuovo `/manual` o `/entrata` annulla da solo un inserimento manuale rimasto aperto.
- Se una conversazione iniziata prima di un aggiornamento mostra ancora i vecchi pulsanti per unità o categoria, usa `/annulla` e ricomincia.

Per la prima prova usa una descrizione chiaramente riconoscibile e controlla con attenzione anno, conto, direzione, tipologia, unità predefinita e importo. Non condividere i dati della spesa in chat con altre persone.

### Ultime spese e pulizia

**📋 Ultime operazioni** (o `/ultime`) mostra le ultime 10 spese: ✅ salvata e verificata, 🧪 prova senza salvataggio, ⚠️ da controllare oppure ⏳ in attesa o in corso. Le operazioni annullate o mai confermate non compaiono. Nei riepiloghi compaiono solo i campi compilati; i percorsi e i dettagli tecnici vengono inviati solo all'amministratore. La pulizia e l'aggiornamento delle opzioni si trovano nella schermata **Amministrazione**.

`/pulisci` (solo amministratore) svuota la memoria del bot. Cancella la coda, l'elenco di `/ultime`, le operazioni aperte, i file temporanei, i log e la diagnostica. Non cancella nulla nel portale AGESCI e non tocca le ricevute archiviate.

1. Su Telegram apri **Amministrazione → Pulisci cronologia**, oppure invia `/pulisci`.
2. Leggi l'avviso e premi **Sì, pulisci**; premi **No, lascia stare** per lasciare tutto com'è.
3. Il bot risponde con il numero di spese e di file eliminati.

### Riepilogo delle casse

Nei messaggi Telegram l'abbreviazione `Co.ca` viene mostrata come `Co. ca`, per evitare che sia interpretata come un link. Il nome effettivo sul portale e nel database non cambia.

L'amministratore vede anche le somme di tutte le casse e conti: saldo iniziale, entrate, uscite e saldo finale. Le somme usano lo stesso riepilogo del portale, anche quando viene mostrata una copia conservata con avviso e timestamp; non sono ricavate dalle sole operazioni del bot.

La modalità reale è il comportamento predefinito e non viene più indicata con una scritta nei menu o durante l'inserimento. Solo l'amministratore vede «Modalità PROVA» quando attiva. L'esito di una simulazione continua a dire chiaramente che non è stato salvato nulla, anche agli altri utenti.

`/riepilogo` legge dal portale AGESCI, in sola lettura, i saldi di tutte le casse dell'anno scout corrente. Lo possono usare tutti gli utenti autorizzati e non modifica nulla.

1. Su Telegram invia `/riepilogo`.
2. Compare «⏳ Leggo i saldi dal portale…». Il bot legge la tabella generale di Prima Nota, senza entrare nelle singole casse.
3. Il messaggio si trasforma nel riepilogo. Per ogni cassa vedi:
   - il saldo attuale, cioè quanto dovresti avere in contanti o sul conto;
   - le entrate e le uscite;
   - il saldo iniziale.
4. Premi **📈 Dettagli** per vedere l'andamento mese per mese e le ultime 3 operazioni. Solo per questa vista il bot entra nei registri delle singole casse, senza modificare nulla.
5. Premi **⬅️ Anno …** per vedere l'anno scout precedente, **Anno … ➡️** per tornare avanti, oppure **🔄 Aggiorna** per rileggere il portale e tornare alla vista compatta.

Ogni lettura riuscita salva in SQLite uno **snapshot persistente dei soli saldi del portale**, separato per anno scout e con data e ora di lettura. Se compare «❌ Non riesco a leggere i saldi adesso», il bot mostra anche lo snapshot dello **stesso anno**, se disponibile, preceduto da «Ultimi dati letti dal portale il … alle …» e dall'avviso che sono dati non aggiornati. Non calcola mai i saldi dalle operazioni locali del bot. Una lettura fallita o invalida non sovrascrive lo snapshot precedente.

La tabella generale deve essere completa e gli importi coerenti, altrimenti viene segnalato un errore. Nella vista Dettagli, se compare «⚠️ Il portale mostra solo … righe su …», il saldo è comunque quello del portale, ma andamento e ultime operazioni sono parziali. Se Dettagli fallisce, l'eventuale cache viene mostrata **solo come saldi**, con «dettagli non disponibili»: non sostituisce andamento e operazioni.

### Lettura e resoconto giornaliero dell'amministratore

Con il bot acceso, **ogni mezzanotte locale** il bot legge i saldi dell'anno scout corrente dalla tabella generale (`read_ledgers(include_entries=False)`) e aggiorna lo snapshot persistente. Usa `settings.timezone`, configurato da `TZ` (predefinito `Europe/Rome`), compresi i cambi tra ora solare e legale. Non serve un'attività DSM separata.

Solo l'amministratore riceve sempre un tentativo di notifica dell'esito della lettura, riuscita o fallita, e il resoconto del **giorno calendario precedente**:

- conteggi delle operazioni, delle entrate e delle uscite; importi globali e per cassa, calcolati con `Decimal`;
- solo operazioni reali `submitted` con evento di verifica persistito dal bot, incluse quelle riuscite tramite retry;
- escluse prove/dry-run, operazioni incomplete, in coda o fallite e risultati «già presenti»; un evento per operazione evita ricontaggi;
- nessuna descrizione, nota, identità utente o ricevuta nel report o nei suoi log; se non ci sono operazioni compare **zero movimenti**.

**Quale data conta:** il primo evento di registrazione verificata salvato nel DB, convertito nel fuso configurato, **non la data della ricevuta**. Il vecchio `updated_at` cambia anche con l'aggiornamento dei messaggi e non consente una ricostruzione certa; i vecchi `submitted` senza questo evento non vengono conteggiati automaticamente. Le nuove tabelle sono aggiunte senza cancellare o riscrivere le operazioni esistenti.

Lo snapshot resta nel volume del database dopo un riavvio. Se il portale viene letto ma SQLite non può salvare, la notifica distingue lettura riuscita da cache non aggiornata. Se non è possibile calcolare il report, viene mostrato un errore, non uno zero inventato. Il job richiede il bot acceso: non recupera automaticamente mezzanotti perse durante uno spegnimento. Un errore Telegram viene registrato senza contenuti privati; il recapito non è garantibile e non è ritentato automaticamente.

Dopo la pulizia la classifica delle tipologie più usate riparte da zero.

## Verifiche automatiche sul PC

Con Python installato, dalla cartella del progetto:

```powershell
python -m unittest discover -s tests -v
```

Per compilare i moduli senza avviare il bot:

```powershell
python -m compileall -q bot bilancio db storage vision tests
```

Queste verifiche non accedono al portale AGESCI e non contattano Telegram.

`test_portal_browser.py` usa un browser vero su una piccola pagina locale che imita i tempi del portale. Se il browser manca, il test viene saltato: installalo con `python -m playwright install chromium`, oppure imposta `PLAYWRIGHT_BROWSER_CHANNEL=chrome` per usare Chrome.

Per verificare solo snapshot, report e integrazioni relative, con l'ambiente virtuale locale e senza avviare il bot:

```powershell
$env:DRY_RUN = "true"
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_daily.py -v
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_bot_application.py -v
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_receipt_workflow.py -v
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_retry_service.py -v
```

Questi test usano database temporanei e client finti, anche quando simulano esiti reali. `DRY_RUN=true` da solo non autorizza prove manuali su servizi reali.

## Repository GitHub privato

Il repository locale è sul ramo `main`. Dal 29 ottobre 2026 l'utente ha autorizzato commit e push al termine delle modifiche verificate, senza richiedere ogni volta una nuova conferma. L'identità dell'autore viene configurata solo nel repository locale. Si pubblica senza forzature su `main` e `deploy`; il NAS legge `deploy` secondo la procedura di [aggiornamento Git](docs/DEPLOY_GIT_SYNOLOGY.md). Il push non dimostra che la nuova versione sia gia installata sul NAS.

```powershell
git push origin HEAD:refs/heads/main HEAD:refs/heads/deploy
```

Non aggiungere `.env`, ricevute, database, registrazioni non sanificate o credenziali al repository.
