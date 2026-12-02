"""APRIL canonical Exkrutor processor.

Processor responsibilities:
1. accept one normalized request from bot.ru;
2. bind authenticated user/turn identity;
3. synchronize the 12h dialogue state from PostgreSQL through state_manager;
4. run the state-manager search/rerank engine;
5. build the single Interpretation structure;
6. ask C_ARTIFACT_CONTRACT for the rooms/renderers required by that interpretation;
7. make one structured Provider/Luna call;
8. optionally hand an image generation spec to the existing C_APRIL_IMAGES_GENERATOR;
9. build one SceneContract and verify identity before Web delivery;
10. persist the final USER↔APRIL pair.

No alternate route, room register or second memory store is created here.
"""
from __future__ import annotations

from typing import Any
import asyncio
from copy import deepcopy
import base64
import hashlib
import json
import os
import re
import time
import uuid

from blocks.C_ARTIFACT_CONTRACT import (
    MachineRequest,
    MachineResponse,
    MachineScene,
    build_scene_contract,
    get_web_renderer_registration,
    list_registered_rooms,
)
from blocks.dialog_identity import resolve_dialog_identity, assert_identity_match
from blocks.C_COPY_ROOM import attach_copy_block
from blocks.C_FILE_DELIVERY_ROOM import attach_file_delivery_blocks
from blocks.C_VIDEO import (
    MAX_VIDEO_BYTES as _MAX_VIDEO_BYTES,
    classify_video_request as _classify_video_request,
    apply_video_intent_contract as _apply_video_intent_contract,
    execute_video_operation as _execute_c_video_operation,
    build_video_render_block as _build_c_video_render_block,
)
# Import the interpretation module itself instead of importing every symbol
# by name. This keeps startup compatible with a deployment where an older copy
# of interpretation_identity.py is present and lacks the identity helper.
from blocks import interpretation_identity as _interpretation_identity

build_interpretation = _interpretation_identity.build_interpretation
build_question_sequence = _interpretation_identity.build_question_sequence
interpret_request_semantics = _interpretation_identity.interpret_request_semantics
analyze_dialogue_transition = _interpretation_identity.analyze_dialogue_transition
should_sync_active_dialogue_branch = _interpretation_identity.should_sync_active_dialogue_branch
enforce_history_retrieval_route = _interpretation_identity.enforce_history_retrieval_route


def build_interpretation_identity(**kwargs):
    """Use the canonical identity builder, with a boot-safe legacy fallback.

    Older deployed copies of blocks/interpretation_identity.py may not expose
    build_interpretation_identity yet. Do not let that optional helper prevent
    the canonical /api/v1/chat processor from starting.
    """
    builder = getattr(_interpretation_identity, "build_interpretation_identity", None)
    if callable(builder):
        return builder(**kwargs)

    # Compatibility fallback only; the canonical builder above remains the
    # source of truth whenever it is available.
    april_id = str(kwargs.get("april_id") or kwargs.get("user_id") or "").strip()
    dialog_id = str(kwargs.get("dialog_id") or kwargs.get("conversation_id") or "").strip()
    conversation_id = str(kwargs.get("conversation_id") or dialog_id).strip()
    message_id = str(kwargs.get("message_id") or "").strip()
    if not april_id or not dialog_id or not conversation_id or not message_id:
        raise ValueError("april_id, dialog_id, conversation_id and message_id are required")
    result = {
        "interpretation_id": str(kwargs.get("interpretation_id") or f"interp_{uuid.uuid4().hex}"),
        "dialog_id": dialog_id,
        "conversation_id": conversation_id,
        "message_id": message_id,
        "april_id": april_id,
    }
    flow_id = str(kwargs.get("flow_id") or "").strip()
    if flow_id:
        result["flow_id"] = flow_id
    return result
from blocks.provider_router import generate_text
from blocks.state_manager import prepare_dialogue_context
from blocks.text_module import package_provider_response
from storage import (
    init_db,
    is_authenticated_user,
    load_dialogue_asset_payloads,
    load_dialogue_history_details,
    save_dialogue_pair,
    get_user_plan,
    get_free_media_quota_status,
    reserve_free_media_units,
    commit_free_media_reservation,
    release_free_media_reservation,
)


PROCESSOR_VERSION = "april_executor_single_route_v17_free_web_link_routing"
CANONICAL_ROUTE = "/api/v1/chat"


def _apr_timing_log(stage: str, started: float | None = None, **fields: Any) -> None:
    """Low-overhead diagnostic timing; logging must never affect the request path."""
    try:
        payload = {"component": "executor", "stage": stage}
        if started is not None:
            payload["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
        payload.update(fields)
        print("[APRIL_TIMING] " + json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str), flush=True)
    except Exception:
        pass

def _apr_diag_ref(value: Any) -> str:
    """One-way short reference for joining logs without exposing raw user IDs."""
    try:
        raw = str(value or "").strip()
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10] if raw else ""
    except Exception:
        return ""


def _text(value: Any) -> str:
    return str(value or "").strip()


_EXTERNAL_LOOKUP_ACTION = re.compile(
    r"(?:найд\w*|поищ\w*|посмотр\w*|проверь\w*|провер\w*|узнай\w*|открой\w*|"
    r"дай\s+(?:мне\s+)?(?:(?:хоть|люб(?:ую|ые)|несколько|пару|какие[- ]?нибудь|нужн\w*)\s+)?ссылк\w*|"
    r"пришли\s+(?:(?:хоть|люб(?:ую|ые)|несколько|пару|какие[- ]?нибудь)\s+)?ссылк\w*|"
    r"скинь\s+(?:(?:хоть|люб(?:ую|ые)|несколько|пару|какие[- ]?нибудь)\s+)?ссылк\w*|"
    r"отправь\s+(?:(?:хоть|люб(?:ую|ые)|несколько|пару|какие[- ]?нибудь)\s+)?ссылк\w*|"
    r"найти\s+ссылк\w*|search|look\s+up|check\s+(?:the\s+)?site|open\s+(?:the\s+)?site)",
    re.IGNORECASE,
)
_EXTERNAL_LOOKUP_TARGET = re.compile(
    r"(?:интернет\w*|в\s+сет\w*|сайт\w*|веб[- ]?сайт\w*|домен\w*|официальн\w*|источник\w*|"
    r"ссылк\w*|страниц\w*|онлайн|web|website|domain|source|\bdtek\b|дтек|дтэк|детэк|детек|"
    r"укренерг\w*|обленерг\w*|apple|google|telegram|monobank|privatbank|"
    r"проблем\w*|симптом\w*|неисправн\w*|поломк\w*|ремонт\w*|коробк\w*|мкпп|кпп|"
    r"двигател\w*|сцеплен\w*|радиатор\w*|шестерн\w*)",
    re.IGNORECASE,
)
_GENERIC_TOPIC_RESEARCH = re.compile(
    r"(?:найд\w*|поищ\w*|ищи|исследу\w*|search|research|look\s+up)"
    r".{0,45}\b(?:про|об|обо|about|on)\s+[^.!?]{2,}",
    re.IGNORECASE | re.DOTALL,
)
_PRIVATE_SEARCH_TARGET = re.compile(
    r"(?:в\s+(?:истори\w*|переписк\w*|диалог\w*|сообщени\w*|памят\w*|файлах|вложени\w*)|"
    r"из\s+(?:истори\w*|переписк\w*|диалог\w*|сообщени\w*|файлов)|"
    r"наши\s+сообщени\w*|предыдущ\w*\s+(?:ответ|сообщени\w*))",
    re.IGNORECASE,
)
_APRIL_INTERNAL_UI_TARGET = re.compile(
    r"(?:\bаприл\w*|\bapril\b).{0,70}(?:интерфейс|кабинет|истори\w*|кнопк\w*|страниц\w*|веб[- ]?приложен\w*)|"
    r"(?:интерфейс|кабинет|истори\w*|кнопк\w*).{0,70}(?:\bаприл\w*|\bapril\b)",
    re.IGNORECASE,
)


def _looks_like_external_web_lookup(value: Any) -> bool:
    """Detect explicit requests to consult public websites, not April's own UI map."""
    text = _text(value)
    if not text or _APRIL_INTERNAL_UI_TARGET.search(text):
        return False
    if re.search(r"(?i)https?://|\bwww\.|\b[a-z0-9.-]+\.(?:com|org|net|ua|gov|info|io|co\.[a-z]{2})\b", text):
        return True
    if _EXTERNAL_LOOKUP_ACTION.search(text) and _EXTERNAL_LOOKUP_TARGET.search(text):
        return True
    # A direct request for links may include a softener such as "дай хоть ссылки"
    # and a problem/topic rather than the word "internet". Treat that as public
    # research, otherwise Free answers with a generic sentence and no link card.
    explicit_problem_links = bool(re.search(
        r"(?:ссылк\w*|линк\w*|\burl\b).{0,55}(?:проблем\w*|симптом\w*|неисправн\w*|поломк\w*|ремонт\w*|коробк\w*|мкпп|кпп)|"
        r"(?:проблем\w*|симптом\w*|неисправн\w*|поломк\w*|ремонт\w*|коробк\w*|мкпп|кпп).{0,55}(?:ссылк\w*|линк\w*|\burl\b)",
        text, re.I | re.S,
    ))
    if explicit_problem_links:
        return True
    # A natural request like "найди что-нибудь про автомобиль" is a research
    # request even without the literal word "интернет". Keep private-history and
    # attachment searches on their own routes.
    return bool(_GENERIC_TOPIC_RESEARCH.search(text) and not _PRIVATE_SEARCH_TARGET.search(text))


def _is_generic_link_followup(value: Any) -> bool:
    text = _text(value).lower().replace("ё", "е")
    return bool(re.fullmatch(
        r"\s*(?:а\s+)?(?:дай|пришли|скинь|покажи|найди|где)\s+(?:мне\s+)?"
        r"(?:(?:хоть|любую|любые|несколько|пару|какие[- ]?нибудь|эту)\s+)?"
        r"ссылк\w*\s*[.!?…]*\s*",
        text, re.IGNORECASE,
    ))


def _selected_external_web_query(dialogue_context: dict[str, Any]) -> str:
    """Find the selected prior USER request that established an external-site lookup."""
    pairs = dialogue_context.get("selected_pairs") if isinstance(dialogue_context.get("selected_pairs"), list) else []
    recent = dialogue_context.get("recent_exchange_window") if isinstance(dialogue_context.get("recent_exchange_window"), list) else []
    candidates: list[str] = []
    for pair in [*pairs, *recent]:
        if not isinstance(pair, dict):
            continue
        for key in ("source_user_text", "user_request", "user_text", "user"):
            candidate = _text(pair.get(key))
            if candidate:
                candidates.append(candidate)
        digest = pair.get("branch_digest") if isinstance(pair.get("branch_digest"), dict) else {}
        for step in digest.get("steps") or []:
            if isinstance(step, dict):
                candidate = _text(step.get("source_user_text_verbatim") or step.get("user_request"))
                if candidate:
                    candidates.append(candidate)
    for candidate in candidates[:12]:
        if _looks_like_external_web_lookup(candidate):
            return candidate[:700]
    return ""

def _localized_video_status(language: Any, status: str, **values: Any) -> str:
    """Static, zero-network localization for video workflow status messages."""
    key = _text(language).lower().replace("_", "-").split("-", 1)[0]
    if key == "ua":
        key = "uk"
    messages = {
        "pending": {
            "es": "Estoy generando el vídeo y preparando el MP4. Esto puede tardar unos minutos.",
            "de": "Ich erstelle das Video und bereite die MP4-Datei vor. Das kann einige Minuten dauern.",
            "fr": "Je génère la vidéo et prépare le MP4. Cela peut prendre quelques minutes.",
            "it": "Sto generando il video e preparando il file MP4. Potrebbero volerci alcuni minuti.",
            "pl": "Generuję wideo i przygotowuję plik MP4. Może to potrwać kilka minut.",
            "pt": "Estou a gerar o vídeo e a preparar o MP4. Isto pode demorar alguns minutos.",
            "nl": "Ik genereer de video en bereid het MP4-bestand voor. Dit kan enkele minuten duren.",
        },
        "edit_success": {
            "es": "Listo: el vídeo original se editó según lo solicitado. El archivo MP4 se guardó en los artefactos de esta conversación.",
            "de": "Fertig: Das Originalvideo wurde wie gewünscht bearbeitet. Die MP4-Datei wurde in den Artefakten dieses Chats gespeichert.",
            "fr": "Terminé : la vidéo d’origine a été modifiée comme demandé. Le fichier MP4 est enregistré dans les artefacts de cette conversation.",
            "it": "Fatto: il video originale è stato modificato come richiesto. Il file MP4 è stato salvato negli artefatti di questa conversazione.",
            "pl": "Gotowe: oryginalny film został zmodyfikowany zgodnie z prośbą. Plik MP4 zapisano w artefaktach tej rozmowy.",
            "pt": "Concluído: o vídeo original foi editado conforme solicitado. O ficheiro MP4 foi guardado nos artefactos desta conversa.",
            "nl": "Klaar: de oorspronkelijke video is aangepast zoals gevraagd. Het MP4-bestand is opgeslagen bij de artefacten van dit gesprek.",
        },
        "default_success": {
            "es": "Listo: el vídeo dura {duration} s. No indicaste una duración, así que usé el valor predeterminado de 3 s. Para el próximo vídeo, indica la duración en tu solicitud, por ejemplo, «crea un vídeo de 15 segundos». El máximo actual es {limit} s.",
            "de": "Fertig: Das Video dauert {duration} s. Du hast keine Dauer angegeben, daher habe ich den Standardwert von 3 s verwendet. Gib beim nächsten Video die gewünschte Dauer an, zum Beispiel „Erstelle ein 15-Sekunden-Video“. Das aktuelle Maximum beträgt {limit} s.",
            "fr": "Terminé : la vidéo dure {duration} s. Aucune durée n’était indiquée ; j’ai donc utilisé la valeur par défaut de 3 s. Pour la prochaine vidéo, précise la durée dans ta demande, par exemple « crée une vidéo de 15 secondes ». Le maximum actuel est de {limit} s.",
            "it": "Fatto: il video dura {duration} s. Non hai indicato una durata, quindi ho usato il valore predefinito di 3 s. Per il prossimo video, specifica la durata nella richiesta, ad esempio «crea un video di 15 secondi». Il limite attuale è {limit} s.",
            "pl": "Gotowe: film trwa {duration} s. Nie podano czasu trwania, więc użyto domyślnej wartości 3 s. Przy następnym filmie podaj długość w prośbie, na przykład „utwórz film 15-sekundowy”. Obecny limit to {limit} s.",
            "pt": "Concluído: o vídeo tem {duration} s. Não indicaste a duração, por isso usei o valor predefinido de 3 s. No próximo vídeo, indica a duração no pedido, por exemplo, «cria um vídeo de 15 segundos». O limite atual é {limit} s.",
            "nl": "Klaar: de video duurt {duration} s. Je had geen duur opgegeven, dus ik heb de standaardduur van 3 s gebruikt. Vermeld bij je volgende video de gewenste duur, bijvoorbeeld ‘maak een video van 15 seconden’. De huidige limiet is {limit} s.",
        },
        "success": {
            "es": "Vídeo creado: {duration} s. El archivo MP4 se ha guardado en los artefactos de esta conversación.",
            "de": "Video erstellt: {duration} s. Die MP4-Datei wurde in den Artefakten dieses Chats gespeichert.",
            "fr": "Vidéo créée : {duration} s. Le fichier MP4 est enregistré dans les artefacts de cette conversation.",
            "it": "Video creato: {duration} s. Il file MP4 è stato salvato negli artefatti di questa conversazione.",
            "pl": "Wideo zostało utworzone: {duration} s. Plik MP4 zapisano w artefaktach tej rozmowy.",
            "pt": "Vídeo criado: {duration} s. O ficheiro MP4 foi guardado nos artefactos desta conversa.",
            "nl": "Video gemaakt: {duration} s. Het MP4-bestand is opgeslagen bij de artefacten van dit gesprek.",
        },
        "generic_failure": {
            "es": "No se pudo completar la operación de vídeo. No se generó ningún archivo MP4, por lo que April no mostrará una tarjeta de descarga ficticia. Comprueba el archivo original o el proveedor de vídeo y vuelve a intentarlo.",
            "de": "Der Videovorgang ist fehlgeschlagen. Es wurde keine MP4-Datei erstellt, daher zeigt April keine Platzhalter-Downloadkarte an. Prüfe die Quelldatei oder den Videodienst und versuche es erneut.",
            "fr": "L’opération vidéo a échoué. Aucun fichier MP4 n’a été créé ; April n’affichera donc pas de fausse carte de téléchargement. Vérifiez le fichier source ou le fournisseur vidéo, puis réessayez.",
            "it": "L’operazione video non è riuscita. Non è stato creato alcun file MP4, quindi April non mostrerà una scheda di download fittizia. Controlla il file sorgente o il provider video e riprova.",
            "pl": "Operacja wideo nie powiodła się. Nie utworzono pliku MP4, więc April nie pokaże fikcyjnej karty pobierania. Sprawdź plik źródłowy lub dostawcę wideo i spróbuj ponownie.",
            "pt": "A operação de vídeo falhou. Não foi criado qualquer ficheiro MP4, por isso a April não mostrará um cartão de transferência fictício. Verifica o ficheiro de origem ou o fornecedor de vídeo e tenta novamente.",
            "nl": "De videoverwerking is mislukt. Er is geen MP4-bestand gemaakt, dus April toont geen fictieve downloadkaart. Controleer het bronbestand of de videoprovider en probeer het opnieuw.",
        },
        "wallet_not_enabled": {
            "es": "Primero activa la cartera de vídeo independiente en tu perfil. No necesitas Premium para hacerlo.",
            "de": "Aktiviere zuerst das separate Videoguthaben in deinem Profil. Dafür ist Premium nicht erforderlich.",
            "fr": "Activez d’abord le portefeuille vidéo séparé dans votre profil. Premium n’est pas nécessaire.",
            "it": "Attiva prima il portafoglio video separato nel tuo profilo. Non serve Premium.",
            "pl": "Najpierw włącz osobny portfel wideo w swoim profilu. Nie wymaga to Premium.",
            "pt": "Ativa primeiro a carteira de vídeo separada no teu perfil. Não precisas de Premium.",
            "nl": "Schakel eerst de afzonderlijke videowallet in je profiel in. Daarvoor is Premium niet nodig.",
        },
        "wallet_insufficient": {
            "es": "No hay fondos suficientes en la cartera de vídeo independiente. Recárgala en tu perfil y vuelve a intentarlo; no necesitas comprar Premium.",
            "de": "Das separate Videoguthaben reicht nicht aus. Lade es in deinem Profil auf und versuche es erneut; Premium musst du nicht kaufen.",
            "fr": "Le solde du portefeuille vidéo séparé est insuffisant. Rechargez-le dans votre profil et réessayez ; vous n’avez pas besoin d’acheter Premium.",
            "it": "Il saldo del portafoglio video separato è insufficiente. Ricaricalo dal profilo e riprova; non devi acquistare Premium.",
            "pl": "Na osobnym portfelu wideo brakuje środków. Doładuj go w profilu i spróbuj ponownie; nie musisz kupować Premium.",
            "pt": "O saldo da carteira de vídeo separada é insuficiente. Carrega-a no teu perfil e tenta novamente; não precisas de comprar Premium.",
            "nl": "Er staat te weinig saldo op de afzonderlijke videowallet. Waardeer deze op in je profiel en probeer het opnieuw; je hoeft geen Premium te kopen.",
        },
        "rights_not_confirmed": {
            "es": "La generación de vídeo no está disponible temporalmente porque el servidor aún no ha confirmado los derechos de uso comercial del proveedor.",
            "de": "Die Videogenerierung ist vorübergehend nicht verfügbar, da die kommerziellen Nutzungsrechte des Anbieters auf dem Server noch nicht bestätigt wurden.",
            "fr": "La génération vidéo est temporairement indisponible, car les droits d’utilisation commerciale du fournisseur ne sont pas encore confirmés sur le serveur.",
            "it": "La generazione video non è temporaneamente disponibile perché il server non ha ancora confermato i diritti di uso commerciale del provider.",
            "pl": "Generowanie wideo jest tymczasowo niedostępne, ponieważ serwer nie potwierdził jeszcze praw dostawcy do użytku komercyjnego.",
            "pt": "A geração de vídeo está temporariamente indisponível porque o servidor ainda não confirmou os direitos de utilização comercial do fornecedor.",
            "nl": "Videogeneratie is tijdelijk niet beschikbaar omdat de server de commerciële gebruiksrechten van de provider nog niet heeft bevestigd.",
        },
        "api_key_missing": {
            "es": "La clave API del proveedor de vídeo no está configurada en el servidor. Recargar el saldo no ayudará hasta que se configure el proveedor.",
            "de": "Der API-Schlüssel des Videodienstes ist auf dem Server nicht eingerichtet. Eine Aufladung hilft erst, wenn der Anbieter konfiguriert wurde.",
            "fr": "La clé API du fournisseur vidéo n’est pas configurée sur le serveur. Un rechargement ne servira à rien tant que le fournisseur ne sera pas configuré.",
            "it": "La chiave API del provider video non è configurata sul server. Ricaricare il saldo non servirà finché il provider non sarà configurato.",
            "pl": "Klucz API dostawcy wideo nie jest skonfigurowany na serwerze. Doładowanie nie pomoże, dopóki dostawca nie zostanie skonfigurowany.",
            "pt": "A chave da API do fornecedor de vídeo não está configurada no servidor. Carregar o saldo não ajudará até que o fornecedor seja configurado.",
            "nl": "De API-sleutel van de videoprovider is niet ingesteld op de server. Opwaarderen helpt niet totdat de provider is geconfigureerd.",
        },
        "cost_not_configured": {
            "es": "El coste de los créditos del proveedor de vídeo no está configurado. La generación se detuvo para evitar un cobro incorrecto.",
            "de": "Die Kosten der Videocredits sind nicht konfiguriert. Die Erstellung wurde gestoppt, um eine falsche Abbuchung zu vermeiden.",
            "fr": "Le coût des crédits du fournisseur vidéo n’est pas configuré. La génération a été arrêtée afin d’éviter une facturation incorrecte.",
            "it": "Il costo dei crediti del provider video non è configurato. La generazione è stata interrotta per evitare un addebito errato.",
            "pl": "Koszt kredytów dostawcy wideo nie jest skonfigurowany. Generowanie zatrzymano, aby uniknąć błędnego obciążenia.",
            "pt": "O custo dos créditos do fornecedor de vídeo não está configurado. A geração foi interrompida para evitar uma cobrança incorreta.",
            "nl": "De kosten van de videoprovidercredits zijn niet ingesteld. Het genereren is gestopt om een onjuiste afschrijving te voorkomen.",
        },
        "wallet_auth_required": {
            "es": "Se necesita una cuenta de April autenticada para comprar y utilizar créditos de vídeo.",
            "de": "Zum Kaufen und Verwenden von Videocredits ist ein authentifiziertes April-Konto erforderlich.",
            "fr": "Un compte April authentifié est nécessaire pour acheter et utiliser des crédits vidéo.",
            "it": "Per acquistare e utilizzare crediti video è necessario un account April autenticato.",
            "pl": "Do zakupu i wykorzystania kredytów wideo wymagane jest uwierzytelnione konto April.",
            "pt": "É necessária uma conta April autenticada para comprar e utilizar créditos de vídeo.",
            "nl": "Je hebt een geverifieerd April-account nodig om videocredits te kopen en te gebruiken.",
        },
        "duration_unsupported": {
            "es": "No pude interpretar con seguridad esa duración. Indica un número y una unidad, por ejemplo, «15 segundos» o «1 minuto». No se envió ningún trabajo de vídeo ni se descontó saldo.",
            "de": "Ich konnte diese Dauer nicht eindeutig erkennen. Gib bitte eine Zahl mit Einheit an, zum Beispiel „15 Sekunden“ oder „1 Minute“. Es wurde kein Videoauftrag gesendet und kein Guthaben abgezogen.",
            "fr": "Je n’ai pas pu interpréter cette durée avec certitude. Indiquez un nombre et une unité, par exemple « 15 secondes » ou « 1 minute ». Aucune tâche vidéo n’a été envoyée et aucun solde n’a été débité.",
            "it": "Non sono riuscita a interpretare con certezza la durata. Indica un numero e un’unità, ad esempio «15 secondi» o «1 minuto». Non è stato inviato alcun lavoro video e non è stato addebitato credito.",
            "pl": "Nie udało się jednoznacznie odczytać czasu trwania. Podaj liczbę i jednostkę, na przykład „15 sekund” lub „1 minuta”. Nie wysłano zadania wideo ani nie pobrano środków.",
            "pt": "Não consegui interpretar a duração com segurança. Indica um número e uma unidade, por exemplo, «15 segundos» ou «1 minuto». Não foi enviado nenhum trabalho de vídeo nem foi debitado saldo.",
            "nl": "Ik kon de opgegeven duur niet betrouwbaar interpreteren. Vermeld een getal en een eenheid, bijvoorbeeld ‘15 seconden’ of ‘1 minuut’. Er is geen video-opdracht verzonden en er is geen saldo afgeschreven.",
        },
        "duration_limit": {
            "es": "La duración solicitada supera el límite actual. Un vídeo puede durar como máximo {limit} s. Elige una duración de {limit} s o menos; la solicitud no se envió al proveedor.",
            "de": "Die gewünschte Dauer überschreitet das aktuelle Limit. Ein Clip darf höchstens {limit} s lang sein. Wähle {limit} s oder weniger; die Anfrage wurde nicht an den Anbieter gesendet.",
            "fr": "La durée demandée dépasse la limite actuelle. Une vidéo peut durer au maximum {limit} s. Choisissez une durée de {limit} s ou moins ; la demande n’a pas été envoyée au fournisseur.",
            "it": "La durata richiesta supera il limite attuale. Un video può durare al massimo {limit} s. Scegli una durata pari o inferiore a {limit} s; la richiesta non è stata inviata al provider.",
            "pl": "Żądany czas przekracza obecny limit. Film może trwać maksymalnie {limit} s. Wybierz {limit} s lub mniej; żądanie nie zostało wysłane do dostawcy.",
            "pt": "A duração solicitada excede o limite atual. Um vídeo pode ter no máximo {limit} s. Escolhe {limit} s ou menos; o pedido não foi enviado ao fornecedor.",
            "nl": "De gevraagde duur overschrijdt de huidige limiet. Een video mag maximaal {limit} s duren. Kies {limit} s of korter; het verzoek is niet naar de provider verzonden.",
        },
        "provider_rejected": {
            "es": "El proveedor de vídeo rechazó la tarea por una restricción del plan o de los parámetros. Una generación fallida no debe consumir el saldo de vídeo.",
            "de": "Der Videodienst hat den Auftrag wegen einer Tarif- oder Parameterbeschränkung abgelehnt. Ein fehlgeschlagener Vorgang darf das Videoguthaben nicht belasten.",
            "fr": "Le fournisseur vidéo a refusé la tâche en raison d’une restriction liée au forfait ou aux paramètres. Un échec de génération ne doit pas débiter le solde vidéo.",
            "it": "Il provider video ha rifiutato il lavoro per una limitazione del piano o dei parametri. Una generazione non riuscita non deve consumare il saldo video.",
            "pl": "Dostawca wideo odrzucił zadanie z powodu ograniczeń planu lub parametrów. Nieudane generowanie nie powinno obciążać salda wideo.",
            "pt": "O fornecedor de vídeo rejeitou a tarefa devido a uma restrição do plano ou dos parâmetros. Uma geração falhada não deve consumir o saldo de vídeo.",
            "nl": "De videoprovider heeft de taak geweigerd vanwege een abonnements- of parameterbeperking. Een mislukte generatie mag geen videogeld kosten.",
        },
        "provider_credits_insufficient": {
            "es": "El saldo del proveedor Magic Hour no tiene créditos suficientes. No se descontará el saldo de vídeo del usuario por una tarea fallida.",
            "de": "Das Magic-Hour-Anbieterguthaben reicht nicht aus. Bei einem fehlgeschlagenen Auftrag wird dem Nutzer kein Videoguthaben abgezogen.",
            "fr": "Le solde du fournisseur Magic Hour est insuffisant. Le solde vidéo de l’utilisateur ne sera pas débité pour une tâche échouée.",
            "it": "Il saldo del provider Magic Hour non ha crediti sufficienti. Il saldo video dell’utente non verrà addebitato per un’attività non riuscita.",
            "pl": "Saldo dostawcy Magic Hour nie wystarcza. Za nieudane zadanie środki z portfela wideo użytkownika nie zostaną pobrane.",
            "pt": "O saldo do fornecedor Magic Hour não tem créditos suficientes. O saldo de vídeo do utilizador não será debitado por uma tarefa falhada.",
            "nl": "Het Magic Hour-providersaldo bevat onvoldoende credits. Bij een mislukte taak wordt geen videogeld van de gebruiker afgeschreven.",
        },
        "test_account_not_allowed": {
            "es": "El modo de prueba de vídeo está activado, pero esta cuenta de April no está en la lista de cuentas de prueba autorizadas.",
            "de": "Der Video-Testmodus ist aktiviert, aber dieses April-Konto steht nicht auf der Liste der zugelassenen Testkonten.",
            "fr": "Le mode de test vidéo est activé, mais ce compte April ne figure pas dans la liste des comptes de test autorisés.",
            "it": "La modalità di test video è attiva, ma questo account April non è nell’elenco degli account di test autorizzati.",
            "pl": "Tryb testowy wideo jest włączony, ale tego konta April nie ma na liście dozwolonych kont testowych.",
            "pt": "O modo de teste de vídeo está ativo, mas esta conta April não consta da lista de contas de teste autorizadas.",
            "nl": "De videotestmodus is ingeschakeld, maar dit April-account staat niet op de lijst met toegestane testaccounts.",
        },
        "test_cost_not_configured": {
            "es": "Falta configurar la tarifa de cálculo de los créditos de vídeo de prueba en el servidor.",
            "de": "Der Abrechnungssatz für Video-Testcredits ist auf dem Server nicht eingerichtet.",
            "fr": "Le tarif de calcul des crédits vidéo de test n’est pas configuré sur le serveur.",
            "it": "Sul server non è configurata la tariffa di calcolo dei crediti video di prova.",
            "pl": "Na serwerze nie skonfigurowano stawki rozliczeniowej testowych kredytów wideo.",
            "pt": "A taxa de cálculo dos créditos de vídeo de teste não está configurada no servidor.",
            "nl": "Het afrekentarief voor videotestcredits is niet ingesteld op de server.",
        },
        "task_pending": {
            "es": "El proveedor aún está procesando la tarea. El importe sigue reservado; no la envíes de nuevo para evitar crear un duplicado.",
            "de": "Der Anbieter verarbeitet den Auftrag noch. Der Betrag bleibt reserviert; sende den Auftrag nicht erneut, um ein Duplikat zu vermeiden.",
            "fr": "Le fournisseur traite encore la tâche. Le montant reste réservé ; ne la soumettez pas à nouveau afin d’éviter un doublon.",
            "it": "Il provider sta ancora elaborando l’attività. L’importo resta riservato; non inviarla di nuovo per evitare un duplicato.",
            "pl": "Dostawca nadal przetwarza zadanie. Kwota pozostaje zarezerwowana; nie wysyłaj go ponownie, aby uniknąć duplikatu.",
            "pt": "O fornecedor ainda está a processar a tarefa. O valor permanece reservado; não a envies novamente para evitar uma duplicação.",
            "nl": "De provider verwerkt de taak nog. Het bedrag blijft gereserveerd; verstuur de taak niet opnieuw om een duplicaat te voorkomen.",
        },
        "generation_disabled": {
            "es": "La generación de vídeo está desactivada actualmente en la configuración del servidor.",
            "de": "Die Videogenerierung ist derzeit in der Serverkonfiguration deaktiviert.",
            "fr": "La génération vidéo est actuellement désactivée dans la configuration du serveur.",
            "it": "La generazione video è attualmente disattivata nella configurazione del server.",
            "pl": "Generowanie wideo jest obecnie wyłączone w konfiguracji serwera.",
            "pt": "A geração de vídeo está atualmente desativada na configuração do servidor.",
            "nl": "Videogeneratie is momenteel uitgeschakeld in de serverconfiguratie.",
        },
        "persist_failed": {
            "es": "El MP4 se generó, pero la base de datos no confirmó que el artefacto se guardara. April no adjuntará un enlace inaccesible. Comprueba la conexión con PostgreSQL y vuelve a intentarlo.",
            "de": "Die MP4-Datei wurde erstellt, aber die Datenbank hat die Speicherung des Artefakts nicht bestätigt. April hängt keinen nicht verfügbaren Link an. Prüfe die PostgreSQL-Verbindung und versuche es erneut.",
            "fr": "Le MP4 a été généré, mais la base de données n’a pas confirmé l’enregistrement de l’artefact. April ne joindra pas de lien inaccessible. Vérifiez la connexion PostgreSQL et réessayez.",
            "it": "Il file MP4 è stato generato, ma il database non ha confermato il salvataggio dell’artefatto. April non allegherà un link non accessibile. Controlla la connessione a PostgreSQL e riprova.",
            "pl": "Plik MP4 został wygenerowany, ale baza danych nie potwierdziła zapisania artefaktu. April nie dołączy niedostępnego linku. Sprawdź połączenie z PostgreSQL i spróbuj ponownie.",
            "pt": "O MP4 foi gerado, mas a base de dados não confirmou a gravação do artefacto. A April não anexará uma ligação inacessível. Verifica a ligação ao PostgreSQL e tenta novamente.",
            "nl": "Het MP4-bestand is gegenereerd, maar de database heeft het opslaan van het artefact niet bevestigd. April voegt geen ontoegankelijke link toe. Controleer de PostgreSQL-verbinding en probeer het opnieuw.",
        },
    }
    template = messages.get(status, {}).get(key, "")
    if not template:
        return ""
    try:
        return template.format(**values)
    except (KeyError, ValueError):
        return template


def _localized_free_image_edit_notice(language: Any) -> str:
    key = _text(language).lower().replace("_", "-").split("-", 1)[0]
    if key == "uk":
        key = "ua"
    messages = {
        "ru": "Чтобы отредактировать изображение в Free, нужна бонусная медиаоперация за приглашение друга. Поделись ссылкой через окно ограничений или используй Premium.",
        "ua": "Щоб відредагувати зображення у Free, потрібна бонусна медіаоперація за запрошення друга. Поділися посиланням через вікно обмежень або скористайся Premium.",
        "en": "Free image editing requires a referral bonus media operation. Share an invitation from the limit window or use Premium.",
        "es": "En Free puedes editar una imagen existente usando una operación multimedia de bonificación obtenida al invitar a un amigo. Sin esa bonificación, puedes crear imágenes nuevas y analizar archivos dentro del límite compartido.",
        "de": "Mit Free kannst du ein vorhandenes Bild bearbeiten, wenn du eine Bonus-Medienaktion durch das Einladen eines Freundes erhalten hast. Ohne Bonus kannst du weiterhin neue Bilder erstellen und Anhänge innerhalb des gemeinsamen Limits analysieren.",
        "fr": "Avec Free, vous pouvez modifier une image existante en utilisant une opération multimédia bonus obtenue en invitant un ami. Sans bonus, vous pouvez toujours créer de nouvelles images et analyser des pièces jointes dans la limite commune.",
        "it": "Con Free puoi modificare un'immagine esistente usando un'operazione multimediale bonus ottenuta invitando un amico. Senza bonus puoi comunque creare nuove immagini e analizzare allegati entro il limite condiviso.",
        "pl": "W Free możesz edytować istniejący obraz, wykorzystując bonusową operację multimedialną otrzymaną za zaproszenie znajomego. Bez bonusu nadal możesz tworzyć nowe obrazy i analizować załączniki w ramach wspólnego limitu.",
        "pt": "No Free, podes editar uma imagem existente usando uma operação multimédia de bónus recebida ao convidar um amigo. Sem esse bónus, continuas a poder criar imagens novas e analisar anexos dentro do limite partilhado.",
        "nl": "Met Free kun je een bestaande afbeelding bewerken met één bonus-mediahandeling die je krijgt door een vriend uit te nodigen. Zonder bonus kun je nog nieuwe afbeeldingen maken en bijlagen analyseren binnen de gedeelde limiet.",
    }
    return messages.get(key, messages["en"])


def _localized_free_media_limit_notice(language: Any) -> str:
    key = _text(language).lower().replace("_", "-").split("-", 1)[0]
    if key == "uk":
        key = "ua"
    messages = {
        "ru": "Бесплатные операции с изображениями и вложениями закончились. Открой окно лимита, чтобы поделиться ссылкой или дождаться восстановления доступа. Текстовое общение остаётся доступным.",
        "ua": "Безкоштовні операції із зображеннями та вкладеннями вичерпано. Відкрий вікно ліміту, щоб поділитися посиланням або дочекатися відновлення доступу. Текстове спілкування залишається доступним.",
        "en": "Your free image and attachment operations are used up. Open the limit window to share an invite link or wait for access to reset. Text chat remains available.",
        "es": "Has agotado las operaciones gratuitas de imágenes y archivos. Abre la ventana del límite para compartir una invitación o esperar a que se restablezca el acceso. El chat de texto sigue disponible.",
        "de": "Deine kostenlosen Bild- und Dateiaktionen sind aufgebraucht. Öffne das Limitfenster, um einen Einladungslink zu teilen oder auf die Freigabe zu warten. Der Textchat bleibt verfügbar.",
        "fr": "Vos opérations gratuites sur les images et pièces jointes sont épuisées. Ouvrez la fenêtre de limite pour partager une invitation ou attendre le rétablissement de l’accès. Le chat texte reste disponible.",
        "it": "Hai esaurito le operazioni gratuite per immagini e allegati. Apri la finestra del limite per condividere un invito o attendere il ripristino dell’accesso. La chat testuale resta disponibile.",
        "pl": "Wykorzystano bezpłatne operacje obrazów i załączników. Otwórz okno limitu, aby udostępnić zaproszenie lub poczekać na przywrócenie dostępu. Czat tekstowy pozostaje dostępny.",
        "pt": "Esgotaste as operações gratuitas de imagens e anexos. Abre a janela do limite para partilhar um convite ou aguardar a reposição do acesso. O chat de texto continua disponível.",
        "nl": "Je gratis bewerkingen voor afbeeldingen en bijlagen zijn op. Open het limietvenster om een uitnodiging te delen of te wachten tot de toegang wordt hersteld. Tekstchat blijft beschikbaar.",
    }
    return messages.get(key, messages["en"])


def _local_text_provider_packet(answer: str, identity: dict[str, Any], *, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    registration = get_web_renderer_registration("text")
    return {"machine_response": {
        "answer": answer,
        "content": answer,
        "summary": answer[:180],
        "render_blocks": [{
            "type": "text",
            "renderer": registration.get("renderer", "MessageTextBlock"),
            "viewer": registration.get("viewer", "MessageTextBlock"),
            "content": answer,
        }],
        "artifacts": [],
        "metadata": {"identity": identity, "provider_calls": 0, **(metadata or {})},
        "internal_answer_en": answer,
    }}




def _has_concrete_image_source(block: Any) -> bool:
    """Accept actual image/cache/vector sources; reject prompt-only image placeholders."""
    if not isinstance(block, dict):
        return False
    source_prefixes = (
        "data:image/", "blob:", "https://", "http://", "/api/v1/images/",
        "/api/images/", "/images/", "/uploads/", "april-cache://",
        "april_cached_visual://", "feather-asset://",
    )
    def visit(value: Any, key_hint: str = "", depth: int = 0) -> bool:
        if depth > 7 or value is None:
            return False
        if isinstance(value, str):
            candidate = value.strip()
            low = candidate[:512].lower()
            if low.startswith(source_prefixes):
                return True
            if re.search(r"<svg(?:\s|>)", candidate[:1024], re.IGNORECASE):
                return True
            if re.search(r"(?:^|\s)[^\s<>\"']+\.(?:png|jpe?g|webp|gif|avif|svg)(?:[?#]\S*)?$", candidate, re.IGNORECASE):
                return True
            if key_hint in {"base64", "image_base64", "imagebase64", "data"} and len(candidate) >= 256:
                return bool(re.fullmatch(r"[A-Za-z0-9+/=\s]+", candidate))
            return False
        if isinstance(value, (list, tuple)):
            return any(visit(item, key_hint, depth + 1) for item in value)
        if not isinstance(value, dict):
            return False
        media_keys = {
            "src", "url", "image_url", "imageurl", "asset_url", "asseturl", "uri",
            "data_uri", "datauri", "image_data_uri", "imagedatauri", "image_base64",
            "imagebase64", "base64", "svg", "svg_content", "svgcontent", "image",
            "images", "gallery", "items", "sources", "source", "media", "visual",
            "visuals", "payload", "data", "artifact", "artifacts", "content", "metadata",
            "asset_name", "image_asset_name", "asset_path", "image_asset_path",
        }
        for key, child in value.items():
            normalized = str(key).replace("-", "_").lower()
            if normalized not in media_keys:
                continue
            if normalized in {"asset_name", "image_asset_name", "asset_path", "image_asset_path"}:
                name = str(child or "").strip()
                if name and re.search(r"\.(?:png|jpe?g|webp|gif|avif|svg)(?:[?#].*)?$", name, re.IGNORECASE):
                    return True
                continue
            if visit(child, normalized, depth + 1):
                return True
        return False
    return visit(block)

def _is_structured_3d_graph_block(block: Any) -> bool:
    if not isinstance(block, dict):
        return False
    block_type = _text(block.get("type") or block.get("artifact_type")).lower()
    if block_type not in {"graph", "chart", "plot"}:
        return False
    payload = block.get("payload") if isinstance(block.get("payload"), dict) else {}
    if not payload and isinstance(block.get("artifact"), dict):
        candidate = block["artifact"].get("payload")
        payload = candidate if isinstance(candidate, dict) else {}
    representation = _text(payload.get("representation") or payload.get("graph_type") or payload.get("chart_type")).lower()
    return bool(
        "3d" in representation
        or payload.get("three_d") is True
        or payload.get("dimensions") == 3
        or payload.get("objects_3d")
        or payload.get("spheres")
        or payload.get("surface_grid")
        or payload.get("z_values")
        or any(
            isinstance(point, dict) and ("z" in point or "value_z" in point)
            for series in (payload.get("series") or []) if isinstance(series, dict)
            for point in (series.get("points") or series.get("data") or [])
        )
    )


def _compact_question_search(
    context: dict[str, Any],
    query: str = "",
    semantics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Bounded per-question retrieval context for the existing Provider sequence."""
    if not isinstance(context, dict):
        return {"status": "unavailable", "relation": "NEW", "context": []}

    def compact_pair(item: Any) -> dict[str, Any]:
        if not isinstance(item, dict):
            return {}
        # Keep per-question retrieval semantic and bounded. Carry the selected
        # source's lossless structure as an internal hand-off to Provider's
        # _select_protected_structured_data(). Provider extracts it into the single
        # top-level PROTECTED_STRUCTURED_DATA lane before prompt compaction; the
        # REQUEST_SEQUENCE serializer later removes this sidecar, so it is not
        # duplicated into every model-facing subtask.
        sections = []
        for section in (item.get("sections") or [])[:4]:
            if not isinstance(section, dict):
                continue
            sections.append({
                "heading": _text(section.get("heading"))[:80],
                "summary": _text(section.get("summary"))[:150],
                "order": section.get("order"),
                "message_id": _text(section.get("message_id"))[:120],
            })
        compact = {
            "topic": _text(item.get("topic"))[:100],
            "user": _text(item.get("user"))[:180],
            "april": _text(item.get("april"))[:420],
            "sections": sections,
            "message_id": _text(item.get("message_id"))[:120],
            "same_dialog": bool(item.get("same_dialog")),
            "created_at": item.get("created_at"),
            "history_time_relation": _text(item.get("history_time_relation"))[:48],
            "history_time_label": _text(item.get("history_time_label"))[:140],
            "history_age_minutes": item.get("history_age_minutes"),
            "history_gap_minutes": item.get("history_gap_minutes"),
            "dialogue_assets": {
                "user_inputs": [dict(asset) for asset in ((item.get("dialogue_assets") or {}).get("user_inputs") or [])[:4] if isinstance(asset, dict)],
                "april_outputs": [dict(asset) for asset in ((item.get("dialogue_assets") or {}).get("april_outputs") or [])[:4] if isinstance(asset, dict)],
            } if isinstance(item.get("dialogue_assets"), dict) else {},
        }
        # Do not reconstruct structured data from clipped text. Preserve the exact
        # source payload (including its source_message_id/checksum) only when it is
        # a real, value-bearing structure; Provider will validate/route it by source.
        protected = item.get("protected_structured_data")
        if (
            isinstance(protected, dict)
            and isinstance(protected.get("items"), list)
            and protected.get("items")
            and _text(protected.get("source_answer"))
        ):
            compact["protected_structured_data"] = protected
        return compact

    anchor = context.get("anchor") if isinstance(context.get("anchor"), dict) else {}
    section = context.get("selected_section") if isinstance(context.get("selected_section"), dict) else {}
    # History lookup is ranked across the retained window (up to five pairs);
    # active continuation carries up to ten chronological USER↔APRIL exchanges.
    relation = _text(context.get("relation") or "NEW").upper()
    history_request = bool(context.get("history_request") or (semantics or {}).get("history_request"))
    pair_limit = 5 if history_request else (10 if relation == "CONTINUE" else (3 if context.get("contextual_history_match") else 1))
    pairs = [compact_pair(item) for item in (context.get("selected_pairs") or [])[:pair_limit]]
    pairs = [item for item in pairs if item]
    pending = context.get("pending_clarification") if isinstance(context.get("pending_clarification"), dict) else {}
    options = []
    for item in (pending.get("options") or [])[:3]:
        if not isinstance(item, dict):
            continue
        options.append({
            "topic": _text(item.get("topic"))[:90],
            "heading": _text(item.get("heading"))[:90],
            "summary": _text(item.get("summary"))[:140],
            "message_id": _text(item.get("message_id"))[:120],
        })
    semantics = dict(semantics or {})
    history_request = bool(context.get("history_request") or semantics.get("history_request"))
    history_time_search = context.get("history_time_search") if isinstance(context.get("history_time_search"), dict) else {}
    temporal_history_lookup = bool(history_time_search.get("requested"))
    topic_index = []
    if history_request and not temporal_history_lookup:
        topic_index = [
            {
                "number": item.get("number"),
                "topic": _text(item.get("topic"))[:100],
                "summary": _text(item.get("summary"))[:160],
                "last_question": _text(item.get("last_question"))[:100],
                "message_id": _text(item.get("message_id"))[:120],
            }
            for item in (context.get("topic_index") or [])[:5] if isinstance(item, dict)
        ]
    history_topics = [
        {
            "number": item.get("number"),
            "topic": _text(item.get("topic"))[:100],
            "summary": _text(item.get("summary"))[:160],
            "last_question": _text(item.get("last_question"))[:100],
            "message_id": _text(item.get("message_id"))[:120],
            "history_age_minutes": item.get("history_age_minutes"),
            "history_age_label": _text(item.get("history_age_label"))[:60],
        }
        for item in (context.get("history_topics") or [])[:5] if isinstance(item, dict)
    ] if history_request and not temporal_history_lookup else []
    return {
        "status": "ready",
        "relation": _text(context.get("relation") or "NEW").upper(),
        "history_request": history_request,
        "semantic_intent": _text(semantics.get("primary_intent") or ("HISTORY_RECALL" if history_request else "NEW_INFORMATION")),
        "retrieval_profile": dict(context.get("retrieval_profile") or semantics.get("retrieval_profile") or {}),
        "active_topic_seed": _text((context.get("retrieval_profile") or {}).get("active_topic_seed") or context.get("active_topic"))[:240],
        "search_method": _text((context.get("retrieval_profile") or {}).get("search_method"))[:80],
        "search_direction": _text(semantics.get("direction") or ("SEARCH_DIALOGUE_HISTORY" if history_request else "ANSWER_NEW_REQUEST")),
        "time_scope": _text(semantics.get("time_scope") or "UNSPECIFIED"),
        "history_topics": history_topics,
        "history_time_search": history_time_search,
        "topic_index": topic_index,
        "confidence": round(float(context.get("relation_confidence") or 0.0), 4),
        "reason": _text(context.get("reason"))[:80],
        "topic": (_text(context.get("active_topic")) or _text(query))[:120],
        "anchor": {
            "topic": _text(anchor.get("topic"))[:100],
            "user": _text(anchor.get("user"))[:180],
            "april": _text(anchor.get("april"))[:240],
            "message_id": _text(anchor.get("message_id"))[:120],
        } if anchor else {},
        "selected_section": {
            "topic": _text(section.get("topic"))[:100],
            "heading": _text(section.get("heading"))[:90],
            "summary": _text(section.get("summary"))[:180],
            "order": section.get("order"),
            "message_id": _text(section.get("message_id"))[:120],
        } if section else {},
        "selected_pairs": pairs,
        "explicit_render_reference": dict(context.get("explicit_render_reference") or {}) if isinstance(context.get("explicit_render_reference"), dict) else {},
        "clarification_needed": bool(context.get("clarification_needed")),
        "clarification_prompt": _text(context.get("clarification_prompt"))[:280],
        "clarification_options": options,
    }


def _identity_tuple(identity: dict[str, Any]) -> dict[str, str]:
    return {
        "user_id": _text(identity.get("user_id")),
        "conversation_id": _text(identity.get("conversation_id")),
        "dialog_id": _text(identity.get("dialog_id")),
        "message_id": _text(identity.get("message_id")),
        "flow_id": _text(identity.get("flow_id")),
        "interpretation_id": _text(identity.get("interpretation_id")),
    }


def _select_rooms(interpretation: dict[str, Any]) -> list[dict[str, Any]]:
    """Select registered rooms/engines only from C_ARTIFACT_CONTRACT."""
    intent = interpretation.get("intent") or {}
    input_data = interpretation.get("input") or {}
    selected: list[dict[str, Any]] = []

    required_capabilities: list[str] = []
    if intent.get("wants_image"):
        required_capabilities.extend(["image_generation", "png", "gallery"])
    if intent.get("wants_links"):
        required_capabilities.extend(["link", "url", "preview", "web"])
    if intent.get("wants_code"):
        required_capabilities.extend(["software", "code", "analysis"])
    if intent.get("wants_formula"):
        required_capabilities.extend(["formula", "latex", "math"])
    if intent.get("wants_diagram"):
        required_capabilities.extend(["diagram", "geometry"])
    if intent.get("wants_table"):
        required_capabilities.extend(["table", "structured_data", "tabular"])
    if intent.get("wants_graph"):
        required_capabilities.extend(["graph", "series", "data_visualization"])
    if intent.get("wants_video"):
        required_capabilities.extend([
            "video", "video_analysis", "video_generation", "video_editing",
            "video_render", "timeline_editing", "media_processing",
        ])

    # Domain hints from the current request are additive, never authoritative over
    # the Interpretation decision.
    required_capabilities.extend(
        str(x) for x in interpretation.get("routing_capabilities", []) if str(x)
    )

    seen: set[str] = set()
    for room in list_registered_rooms():
        if not room.enabled or room.room_id in seen:
            continue
        caps = set(room.capabilities)
        if caps.intersection(required_capabilities):
            selected.append(
                {
                    "room": room.room_id,
                    "module": room.module,
                    "capabilities": list(room.capabilities),
                    "artifact_type": room.artifact_type,
                    "room_type": room.room_type,
                    "is_engine": room.is_engine,
                }
            )
            seen.add(room.room_id)

    # Text is always a legal primary output. C-ARTIFACT remains the renderer
    # authority even when no specialized room was selected.
    if not selected:
        selected = [
            {
                "room": room.room_id,
                "module": room.module,
                "capabilities": list(room.capabilities),
                "artifact_type": room.artifact_type,
                "room_type": room.room_type,
                "is_engine": room.is_engine,
            }
            for room in list_registered_rooms(include_engines=False)
            if room.room_id in {"it", "WEB_ROOM"}
        ][:1]

    # For image generation, keep the generator first and gallery renderer second.
    if intent.get("wants_video"):
        ordered: list[dict[str, Any]] = []
        for item in selected:
            if item["room"] == "C_VIDEO" and item not in ordered:
                ordered.append(item)
        selected = ordered + [item for item in selected if item not in ordered]
    if intent.get("wants_image"):
        ordered = []
        for preferred in ("APRIL_IMAGES_GENERATION", "GALLERY_ROOM"):
            for item in selected:
                if item["room"] == preferred and item not in ordered:
                    ordered.append(item)
        selected = ordered + [item for item in selected if item not in ordered]

    return selected


def _renderer_plan(
    interpretation: dict[str, Any],
    selected_rooms: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Ask C-ARTIFACT for concrete Web renderers; no local renderer map."""
    outputs = list((interpretation.get("intent") or {}).get("requested_outputs") or ["text"])
    plan: list[dict[str, Any]] = []
    seen: set[str] = set()

    for output in outputs:
        key = str(output or "text").strip().lower()
        if key in seen:
            continue
        seen.add(key)
        reg = get_web_renderer_registration(key)
        plan.append(
            {
                "output": key,
                "renderer": reg.get("renderer", ""),
                "viewer": reg.get("viewer", ""),
                "payload_keys": list(reg.get("payload_keys") or []),
                "presentation_engine": "McDowell",
                "source_rooms": [
                    item["room"]
                    for item in selected_rooms
                    if item.get("artifact_type") in {key, "gallery" if key == "image" else key}
                    or key in set(item.get("capabilities") or [])
                ],
            }
        )
    return plan



def _final_portrait_prompt(request_text: str, interpretation: dict[str, Any] | None = None) -> str:
    """Build a single-person portrait prompt for an explicit final-photo request or follow-up."""
    source = _text(request_text)
    low = source.lower().replace("ё", "е")
    photo = r"(?:изображени\w*|картинк\w*|портрет\w*|фото\b|фотограф\w*|снимк\w*|image\w*|picture\w*|portrait\w*|photo\w*)"
    final_image_cue = bool(re.search(
        rf"(?:в\s+(?:самом\s+)?конце|напоследок|в\s+завершени\w*|at\s+the\s+end|finally)[\s\S]{{0,170}}?{photo}",
        low, re.IGNORECASE,
    ))
    followup_cue = bool(re.search(
        rf"(?:где|куда\s+дел\w*|не\s+показал\w*|не\s+прикрепил\w*|пропал\w*|missing|where\s+is|where's|where\s+are)[\s\S]{{0,45}}?{photo}|(?:^|\b)а\s+{photo}(?:\s+где)?\b|\b(?:его|ее|её|их|his|her|their)\s+{photo}",
        low, re.IGNORECASE,
    ))
    possessive_or_appearance = bool(re.search(
        rf"\b(?:его|ее|её|их|his|her|their)\s+{photo}|(?:как\s+выгляд\w*|внешност\w*|appearance|look\s+like|portrait\s+of)",
        low, re.IGNORECASE,
    ))
    if not (final_image_cue or followup_cue or possessive_or_appearance):
        return ""

    def collect_pair(pair: Any, out: list[str]) -> None:
        if not isinstance(pair, dict):
            return
        # Only these fields contain actual user/assistant message text. Never
        # recurse into dialogue_transition_analysis, sequence plans, room specs,
        # request_structure or any other interpreter metadata.
        safe_keys = (
            "source_user_text", "user_request", "user", "user_text", "request", "question",
            "source_april_text", "april", "april_text", "assistant_last_message",
            "assistant", "assistant_text", "answer", "response",
            "april_answer_summary", "april_answer_excerpt", "summary",
        )
        internal_context_marker = re.compile(
            r"(?:COUNT_AND_CLASSIFY_CURRENT_REQUEST_TASKS|PROTECTED_CURRENT_INPUT|AUTHENTICATED_IDENTITY|"
            r"CURRENT_USER_PROFILE|REQUEST_SEQUENCE|SCENE_CONTRACT|DIALOGUE_TRANSITION_ANALYSIS|"
            r"C_ARTIFACT_RENDER_PLAN|ROOM_KNOWLEDGE_CONTEXT|ACTIVE_WORK_BRANCH|"
            r"dialogue_transition_analysis|pre_response_analysis|semantic_intent|requested_outputs|"
            r"output_types|machine_request_build|interpretation_ready|system_prompt|token_budget)",
            re.IGNORECASE,
        )
        internal_identifier = re.compile(r"\b[A-Z][A-Z0-9]{2,}(?:_[A-Z0-9]{2,})+\b")
        for key in safe_keys:
            value = pair.get(key)
            if isinstance(value, str):
                candidate = value.strip()
                # Some legacy summaries already contain appended interpreter
                # guidance. Keep their clean natural-language prefix only; never
                # send pipeline labels/instructions to the image provider.
                marker = internal_context_marker.search(candidate)
                if marker:
                    candidate = candidate[:marker.start()].rstrip(" \t\r\n,;:-")
                if len(internal_identifier.findall(candidate)) >= 2:
                    continue
                if candidate and candidate not in out:
                    out.append(candidate[:1400])

    context_values: list[str] = []
    if isinstance(interpretation, dict):
        dialogue = interpretation.get("dialogue") if isinstance(interpretation.get("dialogue"), dict) else {}
        continuation = dialogue.get("continuation_context") if isinstance(dialogue.get("continuation_context"), dict) else {}
        anchor = continuation.get("anchor") if isinstance(continuation.get("anchor"), dict) else {}
        collect_pair(anchor, context_values)
        selected_pairs = continuation.get("selected_pairs") if isinstance(continuation.get("selected_pairs"), list) else []
        for pair in selected_pairs[:6]:
            collect_pair(pair, context_values)
        # Small, plain-text topic/section labels are safe referents; do not walk
        # the rest of the continuation object.
        for label_key in ("active_topic", "topic"):
            label = continuation.get(label_key)
            if isinstance(label, str) and label.strip():
                context_values.append(label.strip()[:240])
    context = "\n".join(context_values)[:9000]

    subject = ""
    # First use a current-turn named person after "про/about"; stop at request clauses.
    name_match = re.search(
        r"(?:\b(?:про|об|о|about)\s+|\b(?:photo|portrait)\s+of\s+)([A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё'’-]*(?:[ \t]+[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё'’-]*){0,3})",
        source, re.IGNORECASE,
    )
    if name_match:
        candidate = name_match.group(1).strip(" .,!?:;—-")
        candidate = re.split(r"[.!?;:\n]|\s+(?:что|кто|как|почему|когда|где|все|всю|всё|его|ее|её|их|опыты|жизнь|биограф\w*|ссылк\w*|ресурс\w*|what|which|and|all|his|her|their|experiments?|life|links?|resources?)\b", candidate, maxsplit=1, flags=re.IGNORECASE)[0].strip()
        if candidate and len(candidate) <= 70:
            subject = candidate
            if re.fullmatch(r"менделеев\w*", subject.lower()):
                subject = "Dmitri Mendeleev (Дмитрий Иванович Менделеев)"

    if subject and len(subject.split()) == 1:
        # The current request may use a declined surname ("Менделеева"). If the
        # active answer supplies the matching canonical full name, use that form.
        stem = subject.lower().rstrip("аоуыеияюы")
        canonical_patterns = (
            r"(?:кто\s+такой|кто\s+такая|биографи\w*|who\s+is|portrait\s+of)\s+([A-ZА-ЯЁ][A-Za-zА-Яа-яЁё.'’-]*(?:[ \t]+[A-ZА-ЯЁ][A-Za-zА-Яа-яЁё.'’-]*){1,3})",
            r"\b([A-ZА-ЯЁ][A-Za-zА-Яа-яЁё.'’-]+(?:\s+[A-ZА-ЯЁ][A-Za-zА-Яа-яЁё.'’-]+){1,3})\b",
        )
        for pattern in canonical_patterns:
            for canonical_match in re.finditer(pattern, context, re.IGNORECASE | re.MULTILINE):
                canonical = canonical_match.group(1).strip(" .,!?:;—-")
                if stem and stem in canonical.lower():
                    subject = canonical
                    break
            if subject and len(subject.split()) > 1:
                break

    if not subject:
        # Prefer explicit article/title subject in the active context.
        patterns = (
            r"(?:кто\s+такой|кто\s+такая|биографи\w*|who\s+is|portrait\s+of)\s+([A-ZА-ЯЁ][A-Za-zА-Яа-яЁё.'’-]*(?:[ \t]+[A-ZА-ЯЁ][A-Za-zА-Яа-яЁё.'’-]*){1,3})",
            r"(?:^|\n)\s*#{1,4}\s*(?:кто\s+такой|кто\s+такая|биографи\w*|who\s+is)\s+([A-ZА-ЯЁ][A-Za-zА-Яа-яЁё.'’-]*(?:[ \t]+[A-ZА-ЯЁ][A-Za-zА-Яа-яЁё.'’-]*){1,3})",
        )
        for pattern in patterns:
            match = re.search(pattern, context, re.IGNORECASE | re.MULTILINE)
            if match:
                subject = match.group(1).strip(" .,!?:;—-")
                break
    if not subject:
        # Last-resort name extraction from context: only proper-name sequences, not prose.
        match = re.search(r"\b([A-ZА-ЯЁ][A-Za-zА-Яа-яЁё.'’-]+(?:\s+[A-ZА-ЯЁ][A-Za-zА-Яа-яЁё.'’-]+){1,3})\b", context)
        if match:
            subject = match.group(1).strip()
    if not subject:
        return ""

    compact_context = re.sub(r"\s+", " ", context)[:700]
    return (
        f"Create one standalone, historically grounded generated portrait of {subject}. "
        f"Resolve identity from this conversation context: {compact_context}. "
        "The result is an illustration inspired by historical references, not an authentic archival photograph. "
        "Show only the person; no infographic, poster, collage, formula sheet, diagram, panel, labels, or text. "
        "Use historically plausible clothing and appearance when reliable context supports it, natural proportions, coherent lighting, and a neutral background."
    )

def _build_image_spec(
    raw: dict[str, Any],
    interpretation: dict[str, Any],
    identity: dict[str, str],
) -> dict[str, Any] | None:
    """Build the canonical image-generation spec without losing a visual plan.

    Models may put the same scene brief in an image artifact spec, an image
    render-block payload, or one of the explicit top-level image prompt fields.
    All of these are accepted only after Interpretation has authorized raster
    generation. Generic answer text is never treated as the image prompt.
    """
    if not bool((interpretation.get("intent") or {}).get("wants_image")):
        return None

    request_text = _text((interpretation.get("input") or {}).get("original_request"))
    _INTERNAL_VISUAL_PROMPT_RE = re.compile(
        r"(?:COUNT_AND_CLASSIFY_CURRENT_REQUEST_TASKS|PROTECTED_CURRENT_INPUT|AUTHENTICATED_IDENTITY|"
        r"CURRENT_USER_PROFILE|REQUEST_SEQUENCE|SCENE_CONTRACT|DIALOGUE_TRANSITION_ANALYSIS|"
        r"C_ARTIFACT_RENDER_PLAN|ROOM_KNOWLEDGE_CONTEXT|ACTIVE_WORK_BRANCH|"
        r"dialogue_transition_analysis|pre_response_analysis|semantic_intent|requested_outputs|"
        r"output_types|machine_request_build|interpretation_ready|system_prompt|token_budget)",
        re.IGNORECASE,
    )

    def _safe_visual_prompt(candidate: Any) -> str:
        value = _text(candidate).strip()
        if not value or len(value) > 6000 or _INTERNAL_VISUAL_PROMPT_RE.search(value):
            return ""
        # A cluster of uppercase snake-case identifiers is almost always an
        # interpreter/pipeline dump, not a user-facing image description.
        if len(re.findall(r"\b[A-Z][A-Z0-9]{2,}(?:_[A-Z0-9]{2,})+\b", value)) >= 2:
            return ""
        if re.search(r"<\|(?:system|assistant|developer|tool)[^|]*\|>|```", value, re.I):
            return ""
        return value

    prompt_keys = (
        "openai_structured_visual_plan_semantic", "visual_generation_prompt",
        "image_prompt", "visual_prompt", "image_description", "visual_description",
        "scene_prompt", "prompt", "description",
    )

    _INTERNAL_CONTEXT_KEY_RE = re.compile(
        r"^(?:authenticated_identity|current_user_profile|request_sequence|protected_current_input|"
        r"protected_structured_data|scene_contract|dialogue_transition_analysis|c_artifact_render_plan|"
        r"room_knowledge_context|active_work_branch|request_structure|semantic_interpretation|"
        r"pre_response_analysis|system_prompt|token_budget|machine_request_build|interpretation_ready)$",
        re.IGNORECASE,
    )

    def _sanitize_visual_context_value(value: Any, depth: int = 0) -> Any:
        """Keep useful visual grounding while stripping interpreter/control-plane dumps."""
        if depth > 6:
            return None
        if isinstance(value, str):
            text_value = value.strip()
            marker = _INTERNAL_VISUAL_PROMPT_RE.search(text_value)
            if marker:
                text_value = text_value[:marker.start()].rstrip(" \t\r\n,;:-")
            if not text_value or len(text_value) > 8000:
                return None
            if len(re.findall(r"\b[A-Z][A-Z0-9]{2,}(?:_[A-Z0-9]{2,})+\b", text_value)) >= 2:
                return None
            if re.search(r"<\|(?:system|assistant|developer|tool)[^|]*\|>|```", text_value, re.I):
                return None
            return text_value
        if isinstance(value, dict):
            result: dict[str, Any] = {}
            for key, child in list(value.items())[:80]:
                key_text = str(key)
                if _INTERNAL_CONTEXT_KEY_RE.fullmatch(key_text):
                    continue
                cleaned = _sanitize_visual_context_value(child, depth + 1)
                if cleaned not in (None, "", [], {}):
                    result[key_text] = cleaned
            return result
        if isinstance(value, (list, tuple)):
            result_list = []
            for child in list(value)[:32]:
                cleaned = _sanitize_visual_context_value(child, depth + 1)
                if cleaned not in (None, "", [], {}):
                    result_list.append(cleaned)
            return result_list
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        return None

    def _first_prompt(value: Any, *, allow_description: bool = True) -> str:
        if not isinstance(value, dict):
            return ""
        keys = prompt_keys if allow_description else prompt_keys[:-1]
        for key in keys:
            candidate = value.get(key)
            safe_candidate = _safe_visual_prompt(candidate)
            if safe_candidate:
                return safe_candidate
        return ""

    def _continuation_visual_prompt() -> str:
        """Build a visual brief from the selected prior answer, not unrelated history."""
        dialogue = interpretation.get("dialogue") if isinstance(interpretation.get("dialogue"), dict) else {}
        if _text(dialogue.get("relation")).upper() != "CONTINUE":
            return ""
        intent = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
        semantic_intent = _text(intent.get("semantic_intent")).upper()
        search_direction = _text(intent.get("search_direction")).upper()
        contextual = semantic_intent in {"TOPIC_CONTINUATION", "ANSWER_FOLLOWUP", "REFERENTIAL_CONTINUATION"} or search_direction in {"RESUME_OR_RETRIEVE_ACTIVE_TOPIC", "SEARCH_ACTIVE_OR_REFERENCED_TOPIC"}
        if not contextual:
            return ""
        continuation = dialogue.get("continuation_context") if isinstance(dialogue.get("continuation_context"), dict) else {}
        candidates: list[dict[str, Any]] = []
        anchor = continuation.get("anchor") if isinstance(continuation.get("anchor"), dict) else {}
        if anchor:
            candidates.append(anchor)
        selected = continuation.get("selected_pairs") if isinstance(continuation.get("selected_pairs"), list) else []
        candidates.extend(item for item in reversed(selected) if isinstance(item, dict))
        description = ""
        for item in candidates:
            for key in ("april", "april_text", "assistant", "answer", "april_text_en", "summary"):
                value = item.get(key)
                if isinstance(value, str) and value.strip():
                    description = value.strip()[:1800]
                    break
            if description:
                break
        if not description:
            section = continuation.get("selected_section") if isinstance(continuation.get("selected_section"), dict) else {}
            description = _text(section.get("summary") or section.get("topic"))[:900]
        if not description or description.casefold() == request_text.casefold():
            return ""
        return (
            "Create an illustration that directly visualizes the relevant prior description. "
            "Preserve its key subjects, setting, and relationships; do not introduce unrelated themes.\n"
            f"Prior assistant description:\n{description}\n"
            f"Current user request:\n{request_text}"
        )[:3000]

    def _canonicalize(candidate: Any, *, raw_plan: Any = None) -> dict[str, Any] | None:
        if not isinstance(candidate, dict):
            return None
        clean = dict(candidate)
        # Specs sometimes arrive wrapped in a render-block's payload/data envelope.
        for nested_key in ("spec", "render_spec", "image_spec"):
            nested = clean.get(nested_key)
            if isinstance(nested, dict):
                merged = dict(clean)
                merged.update(nested)
                clean = merged
                break
        semantic = _first_prompt(clean)
        if not semantic:
            semantic = _first_prompt(clean.get("payload")) if isinstance(clean.get("payload"), dict) else ""
        continuation_visual_prompt = _continuation_visual_prompt()
        if continuation_visual_prompt and semantic.strip().casefold() == request_text.casefold():
            semantic = continuation_visual_prompt
            clean["prompt"] = continuation_visual_prompt
        final_portrait_prompt = _final_portrait_prompt(request_text, interpretation)
        if final_portrait_prompt:
            semantic = final_portrait_prompt
            portrait_match = re.search(r"portrait of ([^\n.]+)", final_portrait_prompt, re.IGNORECASE)
            subject = _text(portrait_match.group(1) if portrait_match else "")
            clean["image_subject_only"] = True
            caption_subject = subject or "historical figure"
            lang = str((interpretation.get("display_language") or interpretation.get("language") or (interpretation.get("input") or {}).get("display_language") or "")).lower()
            if lang.startswith(("uk", "ua")):
                clean["image_caption"] = f"Портрет: {caption_subject}."
            elif lang.startswith("fr"):
                clean["image_caption"] = f"Portrait de {caption_subject}."
            elif lang.startswith("en"):
                clean["image_caption"] = f"Portrait of {caption_subject}."
            else:
                clean["image_caption"] = f"Портрет: {caption_subject}."
            clean["openai_structured_visual_plan_raw"] = {
                "rendering_type": "single_portrait",
                "subject": subject,
                "exclude": ["infographic", "poster", "collage", "formulas", "diagrams", "panels", "labels", "text"],
            }
        # Do not downgrade an empty artifact/spec to the original user request
        # here: callers may have a richer candidate later in the same response.
        # The request fallback is applied only after every explicit visual-plan
        # location has been inspected.
        if not semantic:
            return None
        clean["schema"] = "april_image_spec_v1"
        clean["generator_signal"] = "C_APRIL_IMAGES_GENERATOR"
        clean["request_anchor"] = _text(clean.get("request_anchor") or request_text)
        clean["prompt"] = final_portrait_prompt or _text(clean.get("prompt") or semantic)
        clean["openai_structured_visual_plan_semantic"] = semantic
        if isinstance(raw_plan, dict) and not _INTERNAL_VISUAL_PROMPT_RE.search(json.dumps(raw_plan, ensure_ascii=False, default=str)):
            clean.setdefault("openai_structured_visual_plan_raw", raw_plan)
        clean.setdefault("width", 512)
        clean.setdefault("height", 512)
        clean.setdefault("quality", "low")
        clean.setdefault("visual_context", {})
        if not isinstance(clean.get("visual_context"), dict):
            clean["visual_context"] = {}
        clean["visual_context"] = _sanitize_visual_context_value(clean.get("visual_context")) or {}
        # A screenshot-style April navigation illustration must be grounded in the
        # existing screen blueprint. Do not let the image model invent unrelated UI.
        _visual_source = interpretation.get("visual") if isinstance(interpretation.get("visual"), dict) else {}
        _visual_brief = _visual_source.get("site_navigation_visual_brief") if isinstance(_visual_source.get("site_navigation_visual_brief"), dict) else None
        if not _visual_brief and isinstance(interpretation.get("intent"), dict):
            _nested_visual = interpretation["intent"].get("visual") if isinstance(interpretation["intent"].get("visual"), dict) else {}
            _visual_brief = _nested_visual.get("site_navigation_visual_brief") if isinstance(_nested_visual.get("site_navigation_visual_brief"), dict) else None
        if _visual_brief:
            # The navigation brief is useful only as visual grounding. Pass it
            # through the same sanitizer as every other context field so nested
            # interpreter/control-plane metadata cannot leak into image prompts.
            safe_visual_brief = _sanitize_visual_context_value(_visual_brief)
            if isinstance(safe_visual_brief, dict) and safe_visual_brief:
                clean["visual_context"]["site_navigation_visual_brief"] = safe_visual_brief
        clean.setdefault("flow_id", identity["flow_id"])
        clean.setdefault("turn_id", identity["message_id"])
        clean.setdefault("user_id", identity["user_id"])
        clean.setdefault("conversation_id", identity["conversation_id"])
        clean.setdefault("dialogue_sequence_id", identity["dialog_id"])
        dialogue_source = interpretation.get("dialogue") if isinstance(interpretation.get("dialogue"), dict) else {}
        clean.setdefault("dialogue_development", _sanitize_visual_context_value(dialogue_source) or {})
        return clean

    # Canonical form requested by the Provider contract.
    artifacts = raw.get("artifacts")
    if isinstance(artifacts, list):
        for item in artifacts:
            if not isinstance(item, dict):
                continue
            if str(item.get("type") or item.get("artifact_type") or "").strip().lower() not in {"image", "generated_image"}:
                continue
            for candidate in (item.get("spec"), item.get("render_spec"), item.get("payload"), item.get("data"), item):
                result = _canonicalize(candidate, raw_plan=raw)
                if result:
                    return result

    # Compatibility: an image render block may carry the visual plan instead of
    # duplicating it under artifacts[].spec. Do not treat a source URL alone as a
    # prompt; the exact current request is used only by the final safe fallback.
    blocks = raw.get("render_blocks")
    if isinstance(blocks, list):
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if str(block.get("type") or block.get("artifact_type") or "").strip().lower() not in {"image", "gallery"}:
                continue
            payload = block.get("payload") if isinstance(block.get("payload"), dict) else {}
            for candidate in (payload.get("spec"), payload.get("render_spec"), payload, block):
                result = _canonicalize(candidate, raw_plan=raw)
                if result:
                    return result

    direct = raw.get("image_spec")
    if isinstance(direct, dict):
        result = _canonicalize(direct, raw_plan=raw)
        if result:
            return result

    # Some model responses correctly describe the scene but omit the wrapper.
    # Only named image-prompt fields qualify; never use answer/content/summary.
    direct_prompt = _first_prompt(raw, allow_description=False)
    if direct_prompt and request_text:
        return _canonicalize({
            "prompt": direct_prompt,
            "openai_structured_visual_plan_semantic": direct_prompt,
        }, raw_plan=raw)

    # Safe fallback: keep the exact request as anchor, and enrich only a confirmed
    # semantic continuation using its selected prior answer. No topic keywords or
    # global history search are used to manufacture visual context.
    if not request_text:
        return None
    contextual_prompt = _continuation_visual_prompt()
    fallback_prompt = contextual_prompt or request_text
    return _canonicalize({
        "prompt": fallback_prompt,
        "openai_structured_visual_plan_semantic": fallback_prompt,
    }, raw_plan=raw)


async def _generate_image_artifact(
    interpretation: dict[str, Any],
    raw: dict[str, Any],
    identity: dict[str, str],
) -> dict[str, Any] | None:
    spec = _build_image_spec(raw, interpretation, identity)
    if spec is None:
        return None

    from blocks.C_APRIL_IMAGES_GENERATOR import generate_from_spec

    return await generate_from_spec(spec, variant="processor_route")



async def _edit_free_image_artifact(
    interpretation: dict[str, Any],
    visual_context: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Edit a source image after the caller has reserved one Free referral unit."""
    intent = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
    if not bool(intent.get("free_image_edit_bonus_authorized")) or intent.get("image_operation") != "edit":
        return None
    # Reuse the exact, source-aware edit implementation used by Premium. The
    # entitlement check and one-unit reservation remain exclusively in Free.
    from core.Premium_executor import _edit_image_artifact as edit_source_image

    image_context = visual_context or []
    data_uri_sources = sum(
        1 for item in image_context
        if isinstance(item, dict) and any(
            isinstance(item.get(key), str) and item.get(key, "").startswith("data:image/")
            for key in ("image_url", "data_uri", "src", "image_data_uri")
        )
    )
    _apr_timing_log(
        "free_image_edit_source_check", None,
        visual_items=len(image_context),
        data_uri_sources=data_uri_sources,
        instruction_present=bool(_text(intent.get("image_edit_instruction"))),
    )
    result = await edit_source_image(interpretation, image_context)
    if not isinstance(result, dict) or not result.get("success") or not result.get("image_bytes"):
        _apr_timing_log(
            "free_image_edit_source_result_missing", None,
            result_type=type(result).__name__,
            result_success=bool(result.get("success")) if isinstance(result, dict) else False,
            image_bytes_present=bool(result.get("image_bytes")) if isinstance(result, dict) else False,
            visual_items=len(image_context),
            data_uri_sources=data_uri_sources,
        )
        return None

    image_bytes = bytes(result["image_bytes"])
    mime_type = _text(result.get("mime_type") or "image/png")
    image_data_uri = _mime_data_uri(image_bytes, mime_type)
    width = int(result.get("width") or 0)
    height = int(result.get("height") or 0)
    display_language = str((interpretation.get("input") or {}).get("display_language") or "").strip().lower().replace("_", "-")
    if display_language.startswith(("ua", "uk")):
        image_alt = "Відредаговане зображення"
        image_caption = "Результат редагування вихідного зображення"
    elif display_language.startswith("en"):
        image_alt = "Edited image"
        image_caption = "Edited result from the original image"
    else:
        image_alt = "Отредактированное изображение"
        image_caption = "Результат редактирования исходного изображения"
    image_item = {
        "src": image_data_uri,
        "mime_type": mime_type,
        "width": width,
        "height": height,
        "alt": image_alt,
        "caption": image_caption,
    }
    result["artifact"] = {
        "artifact_type": "image",
        "type": "image",
        "operation": "edit",
        "mime_type": mime_type,
        "width": width,
        "height": height,
        "images": [image_item],
        "payload": {
            "kind": "generated_image",
            "artifact_type": "image",
            "operation": "edit",
            "mime_type": mime_type,
            "width": width,
            "height": height,
            "images": [image_item],
        },
    }
    _apr_timing_log(
        "free_image_edit_artifact_ready", None,
        image_bytes=len(image_bytes),
        mime_type=mime_type,
        width=width,
        height=height,
        has_render_source=bool(image_item.get("src")),
    )
    return result

def _build_scene(
    response: MachineResponse,
    identity: dict[str, str],
    interpretation: dict[str, Any],
    turn_index: int,
    route_meta: dict[str, Any],
) -> dict[str, Any]:
    scene = MachineScene(
        scene_id=str(uuid.uuid4()),
        turn_id=identity["message_id"],
        flow_id=identity["flow_id"],
        topic_group=_text(
            (interpretation.get("dialogue") or {}).get("continuation_context", {}).get("active_topic")
        ),
        continuation=(
            _text((interpretation.get("dialogue") or {}).get("relation")).upper()
            == "CONTINUE"
        ),
        user_id=identity["user_id"],
        conversation_id=identity["conversation_id"],
        dialogue_sequence_id=identity["dialog_id"],
        sequence_turn_index=turn_index,
        active_task=dict((interpretation.get("intent") or {})),
        dialogue_state=dict((interpretation.get("dialogue") or {})),
        dialogue_development={
            "interpretation_id": identity["interpretation_id"],
            "memory_search_engine": "state_manager_topic_section_search_v5_clarification",
        },
        result_event={
            "status": "complete",
            "provider_calls": 0 if bool(
                (response.metadata or {}).get("local_clarification")
                or (response.metadata or {}).get("local_policy_response")
            ) else 1,
            "provider_retries": 0,
            "provider_output_limit": 8000,
            "canonical_route": CANONICAL_ROUTE,
        },
        blocks=list(response.render_blocks or []),
        metadata={
            **dict(response.metadata or {}),
            "identity": identity,
            "canonical_route": CANONICAL_ROUTE,
            "route": route_meta,
        },
    )
    contract = build_scene_contract(scene)
    # The canonical builder already creates authenticated_scope. Validate the
    # finished contract (not only the provider response metadata) before it can be
    # serialized or persisted. Missing IDs are failures, not silently accepted.
    contract_payload = contract.__dict__
    assert_identity_match(identity, contract_payload)
    contract_scope = contract_payload.get("authenticated_scope")
    if not isinstance(contract_scope, dict):
        raise ValueError("SCENE_AUTHENTICATED_SCOPE_MISSING")
    expected_scope = {
        "user_id": str(identity.get("user_id") or ""),
        "conversation_id": str(identity.get("conversation_id") or ""),
        "dialogue_sequence_id": str(identity.get("dialog_id") or ""),
    }
    for scope_key, expected_value in expected_scope.items():
        if not expected_value or str(contract_scope.get(scope_key) or "") != expected_value:
            raise ValueError(f"SCENE_AUTHENTICATED_SCOPE_MISMATCH:{scope_key}")
    metadata = contract_payload.get("metadata") if isinstance(contract_payload.get("metadata"), dict) else {}
    scene_identity = metadata.get("identity") if isinstance(metadata.get("identity"), dict) else None
    assert_identity_match(identity, scene_identity)
    if not isinstance(scene_identity, dict) or any(
        str(scene_identity.get(key) or "") != str(identity.get(key) or "")
        for key in ("user_id", "conversation_id", "dialog_id", "message_id", "flow_id", "interpretation_id")
        if identity.get(key)
    ):
        raise ValueError("SCENE_METADATA_IDENTITY_MISMATCH")
    return {
        "answer": response.answer,
        "content": response.content or response.answer,
        "summary": response.summary,
        "render_blocks": contract.render_blocks,
        "scene_contract": contract.__dict__,
        "artifacts": list(response.artifacts or []),
    }


def _mime_data_uri(raw: bytes, mime_type: str) -> str:
    import base64
    return f"data:{mime_type or 'application/octet-stream'};base64," + base64.b64encode(raw).decode("ascii")


def _decode_saved_text(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "cp1251", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _explicit_prior_asset_reference(value: Any) -> bool:
    """Return true only for wording that points to an earlier user/assistant asset."""
    low = _text(value).lower().replace("ё", "е")
    markers = (
        "предыдущее фото", "предыдущую картинку", "предыдущем фото", "прошлое фото",
        "раньше присылал", "которое я присылал", "который я присылал", "которую я присылал",
        "то фото", "та картинка", "тот файл", "предыдущий файл", "предыдущий код",
        "сравни с", "сравни это", "сравни с предыдущ", "вернись к фото", "вернись к файлу",
        "на той картинке", "на предыдущей картинке", "на старой картинке",
        "that image", "previous image", "previous photo", "the earlier file",
        "the file i sent", "the image i sent", "compare with", "compare to previous",
    )
    return any(marker.replace("ё", "е") in low for marker in markers)


def _restore_referenced_scene_render_blocks(
    user_id: str,
    identity: dict[str, Any],
    dialogue_context: dict[str, Any],
    render_blocks: Any,
    requested_outputs: Any,
    current_request: str = "",
) -> list[dict[str, Any]]:
    """Rehydrate saved typed renderers from only the selected authenticated branch.

    Free continuation prompts intentionally carry compact artifact indexes rather
    than full renderer payloads. On an explicit replay request, load the canonical
    selected turns and restore concrete renderer blocks into the one current
    SceneContract. Do not scan the user's whole history or replace an ordinary new
    generation with a stale artifact.
    """
    blocks = [dict(item) for item in (render_blocks or []) if isinstance(item, dict)]
    requested = {str(item or "").strip().lower() for item in (requested_outputs or []) if str(item or "").strip()}
    render_kinds = {kind for kind in requested if kind in {"table", "graph", "diagram", "code", "formula", "copy"}}
    if not render_kinds or not _is_saved_artifact_replay_request(current_request):
        return blocks

    reference = dialogue_context.get("explicit_render_reference") if isinstance(dialogue_context.get("explicit_render_reference"), dict) else {}
    selected_pairs = dialogue_context.get("selected_pairs") or []
    aliases = {
        "table": {"table", "tableblock"},
        "graph": {"graph", "graphblock", "chart", "chartblock", "plot"},
        "diagram": {"diagram", "diagramblock", "flowchart", "schematic"},
        "code": {"code", "codeblock", "script", "scriptblock"},
        "formula": {"formula", "formulablock", "math", "mathblock"},
        "copy": {"copy", "copyblock", "textcopyblock"},
    }

    def _artifact_renderer_kind(value: Any) -> str:
        name = _text(value).lower().replace("_", "").replace("-", "")
        for output_kind, names in aliases.items():
            if name in {item.replace("_", "").replace("-", "") for item in names}:
                return output_kind
        return ""

    available_kinds: set[str] = set()
    source_ids: list[str] = []
    for value in (
        reference.get("message_id"),
        dialogue_context.get("continuation_source_message_id"),
        (dialogue_context.get("anchor") or {}).get("message_id") if isinstance(dialogue_context.get("anchor"), dict) else "",
        *[pair.get("message_id") for pair in selected_pairs if isinstance(pair, dict)],
    ):
        message_id = _text(value)
        if message_id and message_id not in source_ids:
            source_ids.append(message_id)
    anchor_branch_id = _text((dialogue_context.get("anchor") or {}).get("branch_id")) if isinstance(dialogue_context.get("anchor"), dict) else ""
    for pair in selected_pairs:
        if not isinstance(pair, dict):
            continue
        pair_branch_id = _text(pair.get("branch_id"))
        for artifact in (pair.get("assistant_artifact_index") or []):
            if not isinstance(artifact, dict):
                continue
            artifact_branch_id = _text(artifact.get("branch_id") or artifact.get("source_branch_id"))
            if anchor_branch_id and artifact_branch_id and artifact_branch_id != anchor_branch_id:
                continue
            for field in ("kind", "type", "artifact_type", "output_type", "renderer", "viewer", "representation"):
                matched = _artifact_renderer_kind(artifact.get(field))
                if matched:
                    available_kinds.add(matched)
            artifact_source_id = _text(artifact.get("source_message_id") or artifact.get("message_id"))
            if artifact_source_id and artifact_source_id not in source_ids:
                source_ids.append(artifact_source_id)
    reference_kind = _artifact_renderer_kind(reference.get("kind"))
    if reference_kind:
        available_kinds.add(reference_kind)

    # The compact branch digest can legitimately omit assistant_artifact_index.
    # The exact matched message row is still authoritative: inspect its persisted
    # SceneContract payload and restore only renderer kinds requested now.
    eligible_kinds = (render_kinds & available_kinds) if available_kinds else set(render_kinds)
    if not eligible_kinds:
        return blocks
    source_ids = source_ids[:16]
    if not source_ids:
        return blocks

    try:
        rows = load_dialogue_history_details(user_id, source_ids)
    except Exception as exc:
        _apr_timing_log(
            "explicit_render_restore_failed",
            user_key=_apr_diag_ref(user_id),
            message_key=_apr_diag_ref(source_ids[0]),
            error_type=type(exc).__name__,
        )
        return blocks

    expected_dialog = _text(identity.get("dialog_id"))
    expected_conversation = _text(identity.get("conversation_id"))

    def parse_object(value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                return parsed if isinstance(parsed, dict) else {}
            except Exception:
                return {}
        return {}

    def _block_has_payload(kind: str, block: dict[str, Any]) -> bool:
        payload = block.get("payload") if isinstance(block.get("payload"), dict) else {}
        merged = dict(block)
        merged.update(payload)
        if kind == "table":
            headers = merged.get("headers") or merged.get("columns") or merged.get("column_headers")
            rows_data = merged.get("rows") or merged.get("data") or merged.get("values")
            return isinstance(headers, list) and bool(headers) and isinstance(rows_data, list) and bool(rows_data)
        if kind == "code":
            return bool(_text(merged.get("code") or merged.get("content") or merged.get("source")))
        if kind == "graph":
            return bool(merged.get("data") or merged.get("series") or merged.get("points") or merged.get("traces"))
        if kind == "diagram":
            return bool(merged.get("nodes") or merged.get("edges") or merged.get("svg") or merged.get("source"))
        if kind == "formula":
            return bool(_text(merged.get("latex") or merged.get("formula") or merged.get("expression") or merged.get("content")))
        if kind == "copy":
            return bool(_text(merged.get("content") or merged.get("text") or merged.get("value")))
        return False

    row_by_id = {
        _text(row.get("message_id")): row for row in (rows or [])
        if isinstance(row, dict) and _text(row.get("message_id"))
    }
    restored: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    restored_kinds: set[str] = set()
    for source_id in source_ids:
        saved_row = row_by_id.get(source_id)
        if not isinstance(saved_row, dict):
            continue
        if expected_dialog and _text(saved_row.get("dialog_id")) != expected_dialog:
            if not (expected_conversation and _text(saved_row.get("conversation_id")) == expected_conversation):
                continue
        response = parse_object(saved_row.get("structured_response"))
        scene = response.get("scene_contract") if isinstance(response.get("scene_contract"), dict) else {}
        root_blocks = response.get("render_blocks") if isinstance(response.get("render_blocks"), list) else []
        scene_blocks = scene.get("render_blocks") if isinstance(scene.get("render_blocks"), list) else []
        artifact_blocks = response.get("artifacts") if isinstance(response.get("artifacts"), list) else []
        saved_blocks = [*root_blocks, *scene_blocks, *artifact_blocks]
        for saved_block in saved_blocks:
            if not isinstance(saved_block, dict):
                continue
            fields = (
                saved_block.get("type"), saved_block.get("artifact_type"),
                saved_block.get("renderer"), saved_block.get("viewer"),
                saved_block.get("output_type"),
            )
            kind = next((_artifact_renderer_kind(value) for value in fields if _artifact_renderer_kind(value)), "")
            if kind not in eligible_kinds or not _block_has_payload(kind, saved_block):
                continue
            payload = saved_block.get("payload") if isinstance(saved_block.get("payload"), dict) else {}
            title = _text(saved_block.get("title") or payload.get("title") or saved_block.get("filename"))
            signature = (source_id, kind, title)
            if signature in seen:
                continue
            seen.add(signature)
            copied = dict(saved_block)
            copied.setdefault("source_message_id", source_id)
            copied.setdefault("source", "authenticated_dialogue_history")
            restored.append(copied)
            restored_kinds.add(kind)

    if not restored:
        _apr_timing_log(
            "explicit_render_not_found",
            user_key=_apr_diag_ref(user_id),
            message_key=_apr_diag_ref(source_ids[0]),
            renderer=sorted(eligible_kinds),
            reason="selected_retained_pairs_have_no_concrete_requested_payload",
        )
        return blocks

    # Existing saved source blocks replace model placeholders only for the
    # matching renderer. New text and unrelated current renderers stay intact.
    blocks = [
        item for item in blocks
        if _artifact_renderer_kind(item.get("type") or item.get("artifact_type") or item.get("renderer") or item.get("viewer")) not in restored_kinds
    ]
    blocks.extend(restored)
    for item in restored:
        kind = _artifact_renderer_kind(item.get("type") or item.get("artifact_type") or item.get("renderer") or item.get("viewer"))
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        _apr_timing_log(
            "explicit_render_restored",
            user_key=_apr_diag_ref(user_id),
            source_message_key=_apr_diag_ref(item.get("source_message_id")),
            renderer=kind,
            payload_keys=len(payload),
            delivery="scene_contract_replay",
        )
    return blocks


def _image_analysis_reference(value: Any) -> bool:
    """Detect a request to inspect an image when no new image was attached.

    Kept separate from explicit prior-asset references so a user uploading a new
    image and asking what it shows will not accidentally receive an older image.
    """
    low = _text(value).lower().replace("ё", "е")
    markers = (
        "что на картинке", "что на этой картинке", "что изображено",
        "расскажи что на картинке", "опиши картинку", "опиши эту картинку",
        "что на изображении", "что показывает картинка", "что на фото",
        "на основе этой картинки", "по этой картинке", "возьми эту картинку",
        "what is in the image", "what's in the image", "describe the image",
        "describe this image", "what does this picture show", "what is shown in the picture",
        "based on this image", "use this image", "edit this image",
    )
    return any(marker.replace("ё", "е") in low for marker in markers)


def _is_saved_artifact_replay_request(value: Any) -> bool:
    """Detect when a selected prior April output must be reattached losslessly."""
    low = _text(value).lower().replace("ё", "е")
    if not low:
        return False
    artifact_target = bool(re.search(
        r"(?:\bкод\w*|\bскрипт\w*|таблиц\w*|график\w*|диаграмм\w*|"
        r"копирован\w*|\bкопи\b|\bcopy\b|четверостиш\w*|стих\w*|"
        r"файл\w*|документ\w*|\bcode\b|\bgraph\b|\btable\b|\bchart\b)",
        low,
    ))
    replay_action = bool(re.search(
        r"(?:выдай\w*|вывед\w*|покаж\w*|верни\w*|восстанов\w*|повтор\w*|"
        r"отдай\w*|предостав\w*|скопир\w*|найди\w*|достань\w*|"
        r"где\s+(?:остал[ьт]н\w*|оставш\w*|остаточн\w*)|остал[ьт]н\w*|оставш\w*|остаточн\w*|"
        r"\bshow\b|\breturn\b|\brestore\b|\bretrieve\b|\bprovide\b|"
        r"\bgive\b|\bcopy\b|\bcontinue\b)",
        low,
    ))
    return artifact_target and replay_action


def _requires_original_asset(value: Any, kind: str, cached_summary: str) -> bool:
    """Decide whether a follow-up needs original bytes rather than its sidecar.

    A cached summary is the default continuity representation. Original bytes are
    reattached only when the user explicitly references an earlier asset, asks to
    inspect an image, or requests exact extraction/verification/editing that a
    summary cannot safely supply. Interpretation independently decides generation.
    """
    text = _text(value).lower().replace("ё", "е")
    if not cached_summary or _explicit_prior_asset_reference(text) or _image_analysis_reference(text):
        return True

    if str(kind or "").lower() in {"file", "text_file"}:
        file_inspection_markers = (
            "что в этом файле", "что в файле", "что содержится в файле", "содержимое файла",
            "прочитай файл", "прочти файл", "разбери файл", "проанализируй файл", "посмотри файл",
            "в присланном файле", "в этом документе", "прочитай документ", "разбери документ",
            "добавь в этот файл", "измени этот файл", "обнови этот файл", "открой файл",
            "what is in this file", "what's in this file", "inside the file", "read this file",
            "summarize this file", "analyze this file", "inspect the file", "open the file",
            "in the attached document", "read the attached document", "update this file",
        )
        if any(marker in text for marker in file_inspection_markers):
            return True

    exact_read_markers = (
        "что написано", "что там написано", "прочитай текст", "прочти текст",
        "прочитай номер", "какой номер", "номер документа", "текст на фото",
        "текст на изображении", "перепиши текст", "проверь данные на",
        "приблизь", "увеличь фрагмент", "разбери мелкий текст",
        "read the text", "what does it say", "extract the text", "read the number",
        "zoom in", "verify the details", "transcribe the image", "ocr this",
        "по этому фото", "по этой фотографии", "по этой картинке", "на основе фото",
        "на основе этой картинки", "используй фото как референс", "используй картинку как референс",
        "сделай вариант по фото", "как на этой фотографии", "отредактируй изображение",
    )
    if any(marker in text for marker in exact_read_markers):
        return True

    if str(kind or "").lower() in {"file", "text_file"}:
        source_edit_markers = (
            "исправь код", "исправь файл", "измени файл", "обнови код",
            "улучши код", "оптимизируй код", "перепиши код", "улучши файл",
            "найди ошибку в", "покажи полный код", "разбери строку",
            "исправь этот скрипт", "refactor the code", "fix the code",
            "improve the code", "optimize the code", "rewrite the code",
            "edit the file", "patch the source", "show the full source",
            "trace the bug in",
        )
        if any(marker in text for marker in source_edit_markers):
            return True

    return False


def _source_code_from_block(block: dict[str, Any]) -> tuple[str, str, str] | None:
    language = _text(block.get("language") or block.get("lang") or "text").lower()
    filename = _text(block.get("filename") or "")
    code = _text(block.get("code") or block.get("content") or block.get("text"))
    if not code:
        return None
    # Accept a single fenced block while preserving internal source lines.
    match = re.fullmatch(r"```[\w.+-]*\s*\n(.*?)\n```", code, flags=re.S)
    if match:
        code = match.group(1)
    extensions = {
        "python": "py", "py": "py", "javascript": "js", "js": "js",
        "typescript": "ts", "ts": "ts", "tsx": "tsx", "jsx": "jsx",
        "json": "json", "sql": "sql", "bash": "sh", "shell": "sh",
        "html": "html", "css": "css", "yaml": "yml", "toml": "toml",
        "markdown": "md", "md": "md", "text": "txt",
    }
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else extensions.get(language, "txt")
    allowed_exts = {"py", "js", "ts", "tsx", "jsx", "json", "sql", "sh", "html", "css", "yml", "toml", "md", "txt"}
    if ext not in allowed_exts:
        ext = extensions.get(language, "txt")
    return code, language, ext


def _persist_asset_analysis_summaries(
    uid: str,
    identity: dict[str, str],
    attachment_index: list[dict[str, Any]],
    memory_record: Any,
) -> int:
    """Keep provider-grounded attachment summaries in the canonical memory record."""
    if not isinstance(memory_record, dict):
        return 0

    allowed: list[dict[str, str]] = []
    for item in attachment_index:
        if not isinstance(item, dict):
            continue
        role = _text(item.get("asset_role") or "user_input")
        kind = _text(item.get("kind")).lower()
        if role != "user_input" or kind not in {"image", "text_file", "file"}:
            continue
        if not bool(item.get("source_bytes_attached", True)):
            continue
        filename = os.path.basename(_text(item.get("filename")))[:240]
        message_id = _text(item.get("asset_message_id") or identity.get("message_id"))
        if filename and message_id:
            allowed.append({"filename": filename, "kind": kind, "message_id": message_id, "role": role})

    # De-duplicate index entries contributed by both metadata and content readers.
    deduped: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in allowed:
        key = (item["message_id"], item["filename"], item["kind"])
        if key not in seen:
            seen.add(key)
            deduped.append(item)
    allowed = deduped
    if not allowed:
        return 0

    raw_summaries = memory_record.get("attachment_summaries")
    summaries = [dict(item) for item in raw_summaries if isinstance(item, dict)] if isinstance(raw_summaries, list) else []

    # Compatibility with providers that return the established memory fields but
    # omit per-asset records: only use a fallback when one-to-one attribution is
    # unambiguous. Never copy a composite answer onto every attached file.
    if not summaries:
        images = [item for item in allowed if item["kind"] == "image"]
        files = [item for item in allowed if item["kind"] in {"file", "text_file"}]
        observations = memory_record.get("visual_observations")
        if len(images) == 1 and isinstance(observations, list) and observations:
            summaries.append({
                **images[0],
                "asset_message_id": images[0]["message_id"],
                "summary": "; ".join(_text(item) for item in observations if _text(item))[:1200],
            })
        file_purpose = _text(memory_record.get("file_purpose"))
        if len(files) == 1 and file_purpose:
            symbols = memory_record.get("code_symbols")
            symbol_text = ", ".join(_text(item) for item in symbols[:8] if _text(item)) if isinstance(symbols, list) else ""
            summaries.append({
                **files[0],
                "asset_message_id": files[0]["message_id"],
                "summary": (file_purpose + (f" Key elements: {symbol_text}" if symbol_text else ""))[:1200],
            })

    changed = 0
    for summary_item in summaries[:12]:
        filename = os.path.basename(_text(summary_item.get("filename")))[:240]
        kind = _text(summary_item.get("kind")).lower()
        summary_text = _text(summary_item.get("summary"))[:1200]
        details = summary_item.get("key_details")
        if not isinstance(details, list):
            details = []
        requested_message_id = _text(summary_item.get("asset_message_id") or summary_item.get("message_id"))
        if requested_message_id in {"current", "this_message"}:
            requested_message_id = _text(identity.get("message_id"))
        candidates = [
            item for item in allowed
            if item["filename"] == filename
            and (not kind or item["kind"] == kind)
            and (not requested_message_id or item["message_id"] == requested_message_id)
        ]
        if not candidates and not requested_message_id and filename:
            candidates = [item for item in allowed if item["filename"] == filename and (not kind or item["kind"] == kind)]
        if len(candidates) != 1:
            continue
        target = candidates[0]
        if target["role"] != "user_input" or not summary_text:
            continue
        index_matches = [
            item for item in attachment_index
            if isinstance(item, dict)
            and os.path.basename(_text(item.get("filename")))[:240] == target["filename"]
            and _text(item.get("kind")).lower() == target["kind"]
            and _text(item.get("asset_message_id") or identity.get("message_id")) == target["message_id"]
            and _text(item.get("asset_role") or "user_input") == "user_input"
        ]
        if len(index_matches) != 1:
            continue
        # These bounded semantic fields are saved as part of structured_request
        # inside dialogue_memory; no sidecar-table update is required.
        index_matches[0]["analysis_summary"] = summary_text
        index_matches[0]["analysis_key_details"] = [
            _text(item)[:220] for item in details if _text(item)
        ][:8]
        changed += 1

    if changed:
        print(
            "STATE: DIALOGUE MEMORY ATTACHMENT SUMMARIES INDEXED "
            + json.dumps({"count": changed, "source": "provider_attachment_summaries"}, ensure_ascii=False),
            flush=True,
        )
    return changed


def _bounded_text_file_excerpt(value: Any, limit: int) -> tuple[str, bool]:
    """Bound recalled document text while retaining both its opening and ending."""
    source = _text(value)
    maximum = max(64, int(limit or 0))
    if len(source) <= maximum:
        return source, False
    marker = "\n\n[… middle omitted to fit this plan's single-request context …]\n\n"
    available = max(1, maximum - len(marker))
    head = int(available * 0.68)
    tail = available - head
    return source[:head] + marker + (source[-tail:] if tail else ""), True


def _restore_selected_assets(
    uid: str,
    identity: dict[str, str],
    dialogue_context: dict[str, Any],
    visual_context: list[dict[str, Any]],
    attachments: list[dict[str, Any]],
    file_inputs: list[dict[str, Any]],
    file_contents: list[dict[str, Any]],
    current_request: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Restore sidecars for the selected authenticated turn and original bytes on demand.

    Current uploads take precedence. A known older asset is represented by its
    semantic sidecar for ordinary continuity; original bytes are reattached only
    when precise inspection, editing, comparison, or an uncached first analysis is
    required.
    """
    import base64

    has_current_asset = bool(visual_context or file_inputs or file_contents)
    explicit_prior_reference = _explicit_prior_asset_reference(current_request)
    saved_artifact_replay = _is_saved_artifact_replay_request(current_request)
    relation = _text(dialogue_context.get("relation")).upper()
    contextual_history_match = bool(dialogue_context.get("contextual_history_match"))
    selected = dialogue_context.get("selected_pairs") or []
    anchor = dialogue_context.get("anchor") or {}
    if has_current_asset and not explicit_prior_reference:
        return visual_context, attachments, file_inputs, file_contents, []
    if relation != "CONTINUE" and not contextual_history_match:
        return visual_context, attachments, file_inputs, file_contents, []

    def _pair_has_assets(pair: Any) -> bool:
        if not isinstance(pair, dict):
            return False
        manifest = pair.get("dialogue_assets") if isinstance(pair.get("dialogue_assets"), dict) else {}
        return any(
            isinstance(manifest.get(group), list) and bool(manifest.get(group))
            for group in ("user_inputs", "april_outputs")
        )

    # The selected branch manifest is a positive ownership signal. It lets an
    # ordinary follow-up reuse the image/file even when the user describes its
    # content rather than saying "photo" or "file" explicitly.
    branch_asset_ids: list[str] = []
    branch_pairs = ([anchor] if isinstance(anchor, dict) and anchor else []) + list(selected)
    # Re-issuing artifacts must inspect the selected branch's complete output
    # manifest, not just the first four entries. Ordinary visual continuity keeps
    # the narrower user-input/output scan to avoid mixing old uploads.
    manifest_groups = ("april_outputs",) if saved_artifact_replay else ("user_inputs", "april_outputs")
    for pair in reversed(branch_pairs):
        if not _pair_has_assets(pair):
            continue
        manifest = pair.get("dialogue_assets") if isinstance(pair.get("dialogue_assets"), dict) else {}
        for group in manifest_groups:
            for asset_ref in (manifest.get(group) or [])[:16 if saved_artifact_replay else 4]:
                if isinstance(asset_ref, dict):
                    asset_id = _text(asset_ref.get("message_id") or asset_ref.get("asset_message_id"))
                    if asset_id:
                        branch_asset_ids.append(asset_id)
    branch_asset_ids = list(dict.fromkeys(branch_asset_ids))[:24 if saved_artifact_replay else 8]
    should_restore_branch_asset = bool(branch_asset_ids and (relation == "CONTINUE" or contextual_history_match))
    visual_followup = _image_analysis_reference(current_request)
    if not explicit_prior_reference and not visual_followup and not should_restore_branch_asset and not saved_artifact_replay:
        return visual_context, attachments, file_inputs, file_contents, []

    candidate_message_ids: list[str] = list(branch_asset_ids)
    # The pre-response transition audit can identify the exact active source
    # pair even when the compact State Manager row no longer carries its asset
    # manifest. A replay request must query that authenticated message ID
    # directly; otherwise the model receives a summary but not the source bytes.
    if saved_artifact_replay:
        continuation_source_id = _text(dialogue_context.get("continuation_source_message_id"))
        if continuation_source_id:
            candidate_message_ids.append(continuation_source_id)
        if isinstance(anchor, dict) and _text(anchor.get("message_id")):
            candidate_message_ids.append(_text(anchor.get("message_id")))
        for item in selected:
            if isinstance(item, dict) and _text(item.get("message_id")):
                candidate_message_ids.append(_text(item.get("message_id")))
    if explicit_prior_reference:
        if isinstance(anchor, dict) and _text(anchor.get("message_id")):
            candidate_message_ids.append(_text(anchor.get("message_id")))
        for item in selected:
            if isinstance(item, dict) and _text(item.get("message_id")):
                candidate_message_ids.append(_text(item.get("message_id")))
    candidate_message_ids = list(dict.fromkeys(candidate_message_ids))[:24 if saved_artifact_replay else 8]

    def _load_one_selected_image(message_id: str) -> list[dict[str, Any]]:
        """Read a bounded set of assets from one selected authenticated pair."""
        try:
            database_rows = load_dialogue_asset_payloads(uid, [message_id])
        except Exception:
            database_rows = []
        for database_row in database_rows:
            payloads = database_row.get("asset_payloads") if isinstance(database_row, dict) else []
            if isinstance(payloads, str):
                try:
                    payloads = json.loads(payloads)
                except (TypeError, ValueError):
                    payloads = []
            if not isinstance(payloads, list):
                continue
            restored: list[dict[str, Any]] = []
            for payload in payloads[:16 if saved_artifact_replay else 8]:
                if not isinstance(payload, dict) or _text(payload.get("kind")).lower() not in {"image", "file", "text_file"}:
                    continue
                encoded = _text(payload.get("content_base64"))
                if not encoded or len(encoded) > 12 * 1024 * 1024:
                    continue
                try:
                    content = base64.b64decode(encoded, validate=True)
                except Exception:
                    continue
                if not content or len(content) > 8 * 1024 * 1024:
                    continue
                expected_hash = _text(payload.get("sha256"))
                if expected_hash and hashlib.sha256(content).hexdigest() != expected_hash:
                    continue
                stored_message_id = _text(payload.get("message_id") or database_row.get("message_id"))
                if stored_message_id != message_id:
                    continue
                role = _text(payload.get("asset_role") or "april_output")
                restored.append({
                    "message_id": stored_message_id,
                    "filename": _text(payload.get("filename") or ("april-generated-image.png" if _text(payload.get("kind")).lower() == "image" else "saved-attachment")),
                    "kind": _text(payload.get("kind")).lower(),
                    "mime_type": _text(payload.get("mime_type") or ("image/png" if _text(payload.get("kind")).lower() == "image" else "application/octet-stream")),
                    "content": content,
                    "size_bytes": len(content),
                    "asset_role": role,
                    "text_content": _text(payload.get("text_content")),
                    "metadata": {
                        "source_type": _text(payload.get("source_type") or ("april_generated" if role.lower() == "april_output" else "user_input")),
                        "asset_role": role,
                        "output_type": _text(payload.get("output_type") or _text(payload.get("kind"))),
                        "analysis_summary": _text(payload.get("analysis_summary") or payload.get("prompt"))[:1200],
                        "analysis_key_details": payload.get("analysis_key_details") if isinstance(payload.get("analysis_key_details"), list) else [],
                        "prompt": _text(payload.get("prompt"))[:1200],
                        "width": int(payload.get("width") or 0),
                        "height": int(payload.get("height") or 0),
                    },
                })
                if len(restored) >= (12 if saved_artifact_replay else 4):
                    break
            if restored:
                return restored
        return []

    # Ordinary visual follow-ups stay anchor-first to avoid mixing uploads. When
    # the user explicitly asks to replay generated deliverables, collect the
    # selected branch's APRIL_OUTPUT payloads across its selected turns; otherwise
    # artifacts created in separate messages would silently disappear.
    rows: list[dict[str, Any]] = []
    if saved_artifact_replay:
        output_roles = {"april_output", "assistant_output", "generated", "generated_file", "generated_image", "april_generated"}
        seen_assets: set[tuple[str, str, str]] = set()
        for candidate_message_id in candidate_message_ids:
            for asset in _load_one_selected_image(candidate_message_id):
                role = _text(asset.get("asset_role") or "april_output").lower()
                if role not in output_roles:
                    continue
                signature = (
                    _text(asset.get("message_id")),
                    _text(asset.get("filename")),
                    _text(asset.get("kind")),
                )
                if signature in seen_assets:
                    continue
                seen_assets.add(signature)
                rows.append(asset)
                if len(rows) >= 12:
                    break
            if len(rows) >= 12:
                break
    else:
        for candidate_message_id in candidate_message_ids:
            rows = _load_one_selected_image(candidate_message_id)
            if rows:
                break
    restored_meta: list[dict[str, Any]] = []
    for asset in rows:
        raw = bytes(asset.get("content") or b"")
        if not raw:
            continue
        kind = _text(asset.get("kind")).lower()
        filename = _text(asset.get("filename") or "attachment")
        mime_type = _text(asset.get("mime_type") or "application/octet-stream")
        asset_metadata = asset.get("metadata") if isinstance(asset.get("metadata"), dict) else {}
        source_type = _text(asset_metadata.get("source_type") or kind)
        asset_role = _text(asset_metadata.get("asset_role") or ("april_output" if source_type in {"generated_image", "april_output", "generated_file"} else "user_input"))
        analysis_summary = _text(asset_metadata.get("analysis_summary"))[:1200]
        analysis_key_details = asset_metadata.get("analysis_key_details")
        if not isinstance(analysis_key_details, list):
            analysis_key_details = []
        analysis_key_details = [_text(item)[:220] for item in analysis_key_details if _text(item)][:8]
        restore_original = bool(
            explicit_prior_reference
            or visual_followup
            or _requires_original_asset(current_request, kind, analysis_summary)
            # A generated text/code/file output must be restored losslessly when
            # the user asks to reissue it in another renderer. Its sidecar summary
            # cannot stand in for the source bytes or original wording.
            or (saved_artifact_replay and asset_role.lower() in {
                "april_output", "assistant_output", "generated", "generated_file",
                "generated_image", "april_generated",
            })
            # A visually generated/attached image in the active branch is useful
            # evidence for natural follow-ups such as "is this one darker?" even
            # when the user never says "photo". Reattach images only; documents
            # stay sidecar-first until inspection/editing is actually requested.
            or (should_restore_branch_asset and (kind == "image" or mime_type.startswith("image/")))
        )
        common = {
            "filename": filename,
            "content_type": mime_type,
            "mime_type": mime_type,
            "kind": kind,
            "size_bytes": int(asset.get("size_bytes") or len(raw)),
            "source_type": source_type,
            "asset_role": asset_role,
            "output_type": _text(asset_metadata.get("output_type")),
            "provider_readable": True,
            "recalled_from_memory": True,
            "asset_message_id": _text(asset.get("message_id")),
            "analysis_summary": analysis_summary,
            "analysis_key_details": analysis_key_details,
            "requires_original_analysis": restore_original,
        }
        attachments.append(common)
        metadata_item = {k: common[k] for k in ("filename", "mime_type", "kind", "asset_role", "output_type", "asset_message_id", "analysis_summary", "analysis_key_details")}
        restored_meta.append(metadata_item)

        # Recalled assets with a valid sidecar normally enter the dialogue as
        # semantic context only. Reattach the original bytes for precise reads,
        # explicit references, modifications, or when no sidecar exists yet.
        if not restore_original:
            continue

        if kind == "image" or mime_type.startswith("image/"):
            data_uri = _mime_data_uri(raw, mime_type if mime_type.startswith("image/") else "image/png")
            metadata_item["_content_data_uri"] = data_uri
            metadata_item["width"] = int(asset_metadata.get("width") or 0)
            metadata_item["height"] = int(asset_metadata.get("height") or 0)
            metadata_item["prompt"] = _text(asset_metadata.get("prompt"))[:1200]
            visual_context.append({
                "type": "input_image",
                "image_url": data_uri,
                "filename": filename,
                "source_type": common["source_type"],
                "mime_type": mime_type,
                "recalled_from_memory": True,
                "asset_message_id": common["asset_message_id"],
                "asset_role": asset_role,
                "output_type": common["output_type"],
                "analysis_summary": analysis_summary,
                "analysis_key_details": analysis_key_details,
                "requires_original_analysis": True,
            })
        elif kind == "text_file":
            # Re-decode the preserved original bytes instead of trusting the
            # text_content sidecar: older versions stored only the first 18k
            # characters there, so preferring it would keep old assets clipped
            # even after the input-reader limit is raised.
            decoded_source = _decode_saved_text(raw)
            text_value = decoded_source or _text(asset.get("text_content"))
            source_chars = len(text_value)
            reader_truncated = source_chars > 48000
            file_contents.append({
                "filename": filename,
                "mime_type": mime_type or "text/plain",
                "content": text_value[:48000],
                "size_bytes": len(raw),
                "reader_truncated": reader_truncated,
                "source_chars": source_chars,
                "recalled_from_memory": True,
                "asset_message_id": common["asset_message_id"],
                "asset_role": asset_role,
                "output_type": common["output_type"],
                "analysis_summary": analysis_summary,
                "analysis_key_details": analysis_key_details,
                "requires_original_analysis": True,
            })
        else:
            file_inputs.append({
                "type": "input_file",
                "filename": filename,
                "file_data": _mime_data_uri(raw, mime_type),
                "mime_type": mime_type,
                "size_bytes": len(raw),
                "recalled_from_memory": True,
                "asset_message_id": common["asset_message_id"],
                "asset_role": asset_role,
                "output_type": common["output_type"],
                "analysis_summary": analysis_summary,
                "analysis_key_details": analysis_key_details,
                "requires_original_analysis": True,
            })
    if file_contents:
        # Match the Free ingress cap on recalled assets as well. Without this,
        # a later follow-up could restore the original 48k-character sidecar and
        # bypass the 1,800-token request budget even though the first upload fit.
        total_budget = 2200
        per_file_budget = max(64, total_budget // max(1, len(file_contents)))
        for file_item in file_contents:
            if not isinstance(file_item, dict):
                continue
            original_text = _text(file_item.get("persistence_content") or file_item.get("content"))
            file_item.setdefault("persistence_content", original_text)
            source_chars = int(file_item.get("source_chars") or len(original_text))
            file_item["source_chars"] = source_chars
            excerpt, was_excerpted = _bounded_text_file_excerpt(original_text, per_file_budget)
            file_item["content"] = excerpt
            file_item["reader_truncated"] = bool(file_item.get("reader_truncated")) or was_excerpted

    if restored_meta:
        # Do not place OCR or semantic details from documents into operational
        # logs. The returned metadata still carries the sidecar into Provider.
        log_assets = [
            {
                "filename": item.get("filename"),
                "kind": item.get("kind"),
                "asset_role": item.get("asset_role"),
                "asset_message_id": item.get("asset_message_id"),
                "analysis_cached": bool(item.get("analysis_summary")),
            }
            for item in restored_meta
        ]
        print(
            "STATE: DIALOGUE ASSETS RESTORED "
            + json.dumps({"count": len(restored_meta), "assets": log_assets}, ensure_ascii=False),
            flush=True,
        )
    return visual_context, attachments, file_inputs, file_contents, restored_meta


def _image_payload_bytes(value: Any) -> tuple[bytes, str] | None:
    """Extract generated image bytes for binary asset persistence, if present."""
    import base64
    visited = 0
    stack = [value]
    while stack and visited < 500:
        visited += 1
        item = stack.pop()
        if isinstance(item, dict):
            for key in ("image_data_uri", "data_uri", "src", "url", "image"):
                candidate = item.get(key)
                if isinstance(candidate, str) and candidate.startswith("data:image/") and ";base64," in candidate:
                    header, encoded = candidate.split(",", 1)
                    mime = header[5:].split(";", 1)[0] or "image/png"
                    try:
                        raw = base64.b64decode(encoded, validate=True)
                        if raw:
                            return raw, mime
                    except Exception:
                        pass
            for key in ("image_base64", "base64", "b64_json"):
                candidate = item.get(key)
                if isinstance(candidate, str) and candidate:
                    try:
                        raw = base64.b64decode(candidate, validate=True)
                        if raw and raw.startswith(b"\x89PNG\r\n\x1a\n"):
                            return raw, "image/png"
                    except Exception:
                        pass
            stack.extend(v for v in item.values() if isinstance(v, (dict, list)))
        elif isinstance(item, list):
            stack.extend(v for v in item if isinstance(v, (dict, list)))
    return None


def _strip_inline_binary(value: Any) -> Any:
    """Keep canonical dialogue-memory JSON compact by stripping inline binary payloads."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            low = str(key).lower()
            if low in {"image_base64", "image_data_uri", "data_uri", "file_data", "b64_json"}:
                continue
            if (
                low in {"image_url", "src", "url", "image"}
                and isinstance(item, str)
                and item.startswith("data:")
                and ";base64," in item
            ):
                continue
            cleaned[key] = _strip_inline_binary(item)
        return cleaned
    if isinstance(value, list):
        return [_strip_inline_binary(item) for item in value]
    if isinstance(value, str):
        # Also catch a data URI embedded in a larger JSON/text field, not only
        # values that consist solely of the URI.
        if value.startswith("data:") and ";base64," in value:
            return "[binary payload omitted from persistent dialogue memory]"
        return re.sub(
            r"data:[^,\s;]+(?:;[^,\s;]+)*;base64,[A-Za-z0-9+/=_-]+",
            "[binary payload omitted from persistent dialogue memory]",
            value,
        )
    return value


async def execute(
    user_id: str,
    chat_id: Any = None,
    text: str = "",
    *,
    internal_text: str = "",
    display_language: str = "auto",
    flow_id: str = "",
    conversation_id: str = "",
    dialog_id: str = "",
    message_id: str = "",
    resume_message_id: str = "",
    interpretation_id: str = "",
    visual_context: list[dict[str, Any]] | None = None,
    attachments: list[dict[str, Any]] | None = None,
    file_inputs: list[dict[str, Any]] | None = None,
    file_contents: list[dict[str, Any]] | None = None,
    translation: dict[str, Any] | None = None,
    message_created_at: Any = None,
    **kwargs: Any,
) -> dict[str, Any]:
    pipeline_started = time.perf_counter()
    uid = _text(user_id)
    original = _text(text)
    current_text = _text(internal_text or original)
    # User-visible Free/Premium policy notices follow the authenticated account's
    # saved Settings language, not the language used in the latest chat message.
    restriction_language = _text(kwargs.get("account_language") or display_language or "en")
    try:
        user_utc_offset_minutes = kwargs.get("user_utc_offset_minutes")
        user_utc_offset_minutes = int(float(user_utc_offset_minutes)) if user_utc_offset_minutes is not None else None
        if user_utc_offset_minutes is not None and not (-14 * 60 <= user_utc_offset_minutes <= 14 * 60):
            user_utc_offset_minutes = None
    except (TypeError, ValueError, OverflowError):
        user_utc_offset_minutes = None
    if not uid:
        raise ValueError("USER_ID_REQUIRED")
    file_inputs = [
        dict(item)
        for item in (file_inputs or [])
        if isinstance(item, dict)
        and _text(item.get("file_data"))
    ]
    file_contents = [
        dict(item)
        for item in (file_contents or [])
        if isinstance(item, dict) and _text(item.get("content"))
    ]
    visual_context = [dict(item) for item in (visual_context or []) if isinstance(item, dict)]
    attachments = [dict(item) for item in (attachments or []) if isinstance(item, dict)]
    # Free keeps small user-uploaded source assets with their own dialogue pair,
    # under the existing 12-hour retention. Remove the temporary base64 hand-off
    # immediately so it never enters the Provider prompt or structured_request.
    persistable_input_assets: list[dict[str, Any]] = []
    for attachment in attachments:
        encoded = _text(attachment.pop("persistence_content_base64", ""))
        kind = _text(attachment.get("kind")).lower()
        if encoded and kind in {"image", "file", "text_file"} and len(encoded) <= 12 * 1024 * 1024:
            persistable_input_assets.append({**attachment, "content_base64": encoded})
    if not current_text and not visual_context and not file_inputs and not file_contents:
        raise ValueError("EMPTY_REQUEST")

    # Schema migrations/cleanup are process-start work, not per-message work.
    # Both bootstrap and account verification are blocking DB operations, so keep
    # them off the ASGI event loop to avoid delaying unrelated Free conversations.
    db_started = time.perf_counter()
    require_auth = str(os.getenv("APRIL_REQUIRE_AUTH", "1")).lower() not in {"0", "false", "no"}
    gateway_verified_user_id = _text(kwargs.get("_gateway_auth_verified_user_id"))
    gateway_auth_verified = bool(gateway_verified_user_id and gateway_verified_user_id == uid)
    if gateway_auth_verified:
        # bot.py's get_community_profile() has already authenticated this exact ID
        # against the users row. Do not repeat the same blocking DB read in Free.
        authenticated = True
    else:
        def _bootstrap_and_auth() -> bool:
            init_db()
            return (not require_auth) or is_authenticated_user(uid)
        authenticated = await asyncio.to_thread(_bootstrap_and_auth)
    _apr_timing_log(
        "db_bootstrap_and_auth", db_started, user_key=_apr_diag_ref(uid),
        required=require_auth, authenticated=authenticated,
        reused_gateway_verification=gateway_auth_verified,
    )
    if not authenticated:
        raise ValueError("AUTHENTICATED_USER_REQUIRED")

    identity_started = time.perf_counter()
    payload_identity = {
        "dialog_id": dialog_id or conversation_id,
        "conversation_id": conversation_id or dialog_id,
        "message_id": message_id,
        "flow_id": flow_id,
        "interpretation_id": interpretation_id,
    }
    identity = resolve_dialog_identity(
        payload_identity,
        user_id=uid,
        flow_id=flow_id,
    )
    identity["interpretation_id"] = (
        _text(interpretation_id)
        or build_interpretation_identity(
            april_id=identity["user_id"],
            conversation_id=identity["conversation_id"],
            dialog_id=identity["dialog_id"],
            message_id=identity["message_id"],
            flow_id=identity["flow_id"],
        )["interpretation_id"]
    )
    # Bind the authenticated client's display name to the canonical identity
    # BEFORE Interpretation is built, so Provider receives it in
    # AUTHENTICATED_IDENTITY (not only in the later local interpretation object).
    user_display_name = _text(kwargs.get("user_display_name"))[:80]
    if user_display_name:
        identity["display_name"] = user_display_name
    _apr_timing_log(
        "identity_bind", identity_started, user_key=_apr_diag_ref(uid),
        dialog_key=_apr_diag_ref(identity.get("dialog_id")),
        message_key=_apr_diag_ref(identity.get("message_id")),
        flow_key=_apr_diag_ref(identity.get("flow_id")),
    )

    # First infer the overall semantic direction, intent, time scope and memory
    # need; only then split the request into ordered questions. The classifier is
    # local/deterministic and does not add an API call or replace the existing splitter.
    memory_started = time.perf_counter()
    semantic_started = time.perf_counter()
    semantic_interpretation = interpret_request_semantics(original or current_text)
    if user_utc_offset_minutes is not None:
        semantic_interpretation["user_utc_offset_minutes"] = user_utc_offset_minutes
    _apr_timing_log(
        "semantic_preinterpretation", semantic_started,
        user_key=_apr_diag_ref(uid),
        dialog_key=_apr_diag_ref(identity.get("dialog_id")),
        message_key=_apr_diag_ref(identity.get("message_id")),
        semantic_intent=semantic_interpretation.get("primary_intent"),
        search_direction=semantic_interpretation.get("direction"),
        time_scope=semantic_interpretation.get("time_scope"),
        topic_reference=semantic_interpretation.get("topic_reference"),
        requires_memory=bool(semantic_interpretation.get("requires_memory")),
        history_request=bool(semantic_interpretation.get("history_request")),
        intent_score=semantic_interpretation.get("intent_score"),
        intent_features=semantic_interpretation.get("features"),
        reason=semantic_interpretation.get("reason"),
    )
    question_sequence = build_question_sequence(
        original or current_text, parent_interpretation=semantic_interpretation
    )
    # CURRENT_REQUEST and the original source are often identical. Re-running
    # the deterministic classifier and splitter over the same text adds work and
    # can create two subtly different task lists. Reuse the canonical result when
    # there was no normalization/translation; retain the second pass only when the
    # internal text genuinely differs from the user's original source.
    semantic_source_text = original or current_text
    if current_text == semantic_source_text:
        normalized_semantics = semantic_interpretation
        normalized_sequence = question_sequence
        _apr_timing_log(
            "semantic_sequence_reused", None,
            reason="original_equals_current_request",
            semantic_passes=1,
            sequence_builds=1,
            question_count=len(question_sequence),
        )
    else:
        normalized_semantics = interpret_request_semantics(current_text)
        if user_utc_offset_minutes is not None:
            normalized_semantics["user_utc_offset_minutes"] = user_utc_offset_minutes
        normalized_sequence = build_question_sequence(
            current_text, parent_interpretation=normalized_semantics
        )
        _apr_timing_log(
            "semantic_sequence_normalized", None,
            reason="normalized_text_differs_from_original",
            semantic_passes=2,
            sequence_builds=2,
            question_count=len(question_sequence),
            normalized_question_count=len(normalized_sequence),
        )
    # A self-contained April UI request is resolved against C_IT_ROOM's verified
    # screen/function catalogue. User uploads stay on the rich path; sanitized,
    # plan-compatible IT Room examples are attached separately as GalleryBlock
    # references after answer packaging (never through image generation).
    has_non_voice_attachment = bool(
        visual_context or file_inputs or file_contents
        or any(_text(item.get("kind")).lower() != "voice" for item in attachments)
    )
    direct_site_help_turn = False
    if not has_non_voice_attachment and not _text(resume_message_id):
        try:
            from blocks.C_IT_ROOM import is_site_help_query as _is_site_help_query
            _pragmatic = semantic_interpretation.get("pragmatic_features") if isinstance(semantic_interpretation.get("pragmatic_features"), dict) else {}
            _repair_turn = bool(
                semantic_interpretation.get("active_branch_repair")
                or semantic_interpretation.get("previous_answer_reference")
                or _pragmatic.get("active_branch_repair")
                or _pragmatic.get("previous_answer_reference")
            )
            direct_site_help_turn = bool(_is_site_help_query(current_text)) and not bool(
                semantic_interpretation.get("history_request") or _repair_turn
                or _looks_like_external_web_lookup(current_text)
                or _is_generic_link_followup(current_text)
            )
        except Exception as _site_detect_error:
            _apr_timing_log("site_help_fast_path_detection_failed", None, error=type(_site_detect_error).__name__)
    if direct_site_help_turn:
        semantic_interpretation.update({
            "primary_intent": "NEW_INFORMATION",
            "direction": "ANSWER_NEW_REQUEST",
            "time_scope": "UNSPECIFIED",
            "topic_reference": "SITE_NAVIGATION",
            "requires_memory": False,
            "history_request": False,
            "search_scope": "CURRENT_REQUEST",
            "relation_hint": "NEW",
            "reason": "self_contained_april_ui_navigation_local_room",
            "site_navigation_request": True,
        })
        semantic_features = semantic_interpretation.get("features")
        if not isinstance(semantic_features, dict):
            semantic_features = {}
        semantic_features["site_navigation_request"] = True
        semantic_interpretation["features"] = semantic_features
        normalized_semantics = dict(semantic_interpretation)
        navigation_task = {
            "step_index": 1,
            "request": current_text,
            "semantic_intent": "NEW_INFORMATION",
            "search_direction": "ANSWER_NEW_REQUEST",
            "time_scope": "UNSPECIFIED",
            "topic_reference": "SITE_NAVIGATION",
            "requires_memory": False,
            "history_request": False,
            "semantic_reason": "self_contained_april_ui_navigation_local_room",
            "output_types": ["text"],
            "introduces_current_request_subject": True,
        }
        question_sequence = [navigation_task]
        normalized_sequence = [dict(navigation_task)]

    # Video generation is one render task: duration/style/action clauses are
    # modifiers, not independent text-only questions. Apply this before memory
    # routing so every downstream layer sees the same task and output contract.
    video_plan = _classify_video_request(original or current_text, attachments)
    # Free and Premium share the same C_VIDEO operation contract. New generation
    # and source-video AI edits are both charged through the separate Video Wallet;
    # video analysis remains a non-generating contextual operation.
    if _text(video_plan.get("action")).lower() in {"generate", "edit"}:
        question_sequence = _apply_video_intent_contract(
            {}, video_plan, question_sequence, original or current_text,
        )
        normalized_sequence = question_sequence
    _apr_timing_log(
        "question_decomposition_result",
        user_key=_apr_diag_ref(uid),
        dialog_key=_apr_diag_ref(identity.get("dialog_id")),
        message_key=_apr_diag_ref(identity.get("message_id")),
        question_count=len(question_sequence),
        questions=[{
            "step_index": item.get("step_index"),
            "request_key": _apr_diag_ref(item.get("request")),
            "semantic_intent": item.get("semantic_intent"),
            "output_types": item.get("output_types", ["text"]),
            "search_direction": item.get("search_direction"),
            "time_scope": item.get("time_scope"),
            "history_request": bool(item.get("history_request")),
            "reason": item.get("semantic_reason"),
        } for item in question_sequence],
    )
    has_voice_input = any(_text(item.get("kind")).lower() == "voice" for item in attachments)
    search_kwargs = {
        "dialog_id": identity["dialog_id"],
        "conversation_id": identity["conversation_id"],
        # Only set by a deliberate History-card click; this is a one-turn anchor.
        "resume_message_id": _text(resume_message_id),
        "limit": 12,
        "has_image": bool(visual_context),
        "has_file": bool(file_inputs or file_contents),
        "has_voice": has_voice_input,
    }
    question_contexts: list[dict[str, Any]] = []

    if direct_site_help_turn:
        dialogue_context = {
            "window_hours": 12,
            "relation": "NEW",
            "relation_confidence": 1.0,
            "reason": "direct_site_navigation_local_room_no_memory_lookup",
            "active_topic": current_text[:180],
            "selected_pairs": [], "candidates": [], "matches": [],
            "history_topics": [], "topic_index": [], "known_topic_count": 0,
            "history_request": False, "requested_topic_count": 0,
            "topic_table_markdown": "", "anchor": {}, "selected_section": {},
            "explicit_render_reference": {},
            "clarification_needed": False, "clarification_prompt": "",
            "pending_clarification": {}, "clarification_resolution": {},
            "search": {"relation": "NEW", "total_pairs": 0, "candidate_count": 0},
            "recent_exchange_window": [], "recent_branch_anchor": {},
            "last_turn_link": {}, "retrieval_profile": {},
            "effective_interpretation": dict(semantic_interpretation),
            "semantic_history_search_allowed": False,
            "contextual_history_match": False, "history_time_search": {},
        }
        navigation_search = _compact_question_search(
            dialogue_context, current_text, semantic_interpretation
        )
        navigation_search.update({
            "status": "not_required",
            "reason": "local_site_navigation_no_dialogue_memory",
            "relation": "NEW",
            "semantic_intent": "NEW_INFORMATION",
            "search_direction": "ANSWER_NEW_REQUEST",
        })
        question_sequence[0]["dialogue_search"] = navigation_search
        question_sequence[0]["search_query"] = current_text[:500]
        question_contexts.append(dialogue_context)
        _apr_timing_log(
            "request_question_search", memory_started,
            user_key=_apr_diag_ref(uid),
            dialog_key=_apr_diag_ref(identity.get("dialog_id")),
            message_key=_apr_diag_ref(identity.get("message_id")),
            step_index=1, query_key=_apr_diag_ref(current_text),
            semantic_intent="NEW_INFORMATION", search_direction="ANSWER_NEW_REQUEST",
            history_request=False, relation="NEW", candidates=0, selected_pairs=0,
            topic_index_count=0, status="not_required",
            context_source="site_navigation_local_room",
        )
    elif len(question_sequence) <= 1:
        single_semantics = {
            "schema": "april_request_semantics_v1",
            "primary_intent": semantic_interpretation.get("primary_intent"),
            "direction": semantic_interpretation.get("direction"),
            "time_scope": semantic_interpretation.get("time_scope"),
            "topic_reference": semantic_interpretation.get("topic_reference"),
            "requires_memory": semantic_interpretation.get("requires_memory"),
            "history_request": semantic_interpretation.get("history_request"),
            "search_scope": semantic_interpretation.get("search_scope"),
            "relation_hint": semantic_interpretation.get("relation_hint"),
            "reason": semantic_interpretation.get("reason"),
            "speech_act": semantic_interpretation.get("speech_act"),
            "communicative_act": semantic_interpretation.get("communicative_act"),
            "pragmatic_intent": semantic_interpretation.get("pragmatic_intent"),
            "message_function": semantic_interpretation.get("message_function"),
            "pragmatic_features": semantic_interpretation.get("pragmatic_features", {}),
            "features": semantic_interpretation.get("features", {}),
            "context_signature": semantic_interpretation.get("context_signature", {}),
            "user_utc_offset_minutes": user_utc_offset_minutes,
        }
        dialogue_context = await asyncio.to_thread(
            prepare_dialogue_context,
            uid, current_text, query_interpretation=single_semantics, **search_kwargs
        )
        # State Manager performs a second, grounded local discourse pass against
        # the exact latest USER↔APRIL pair. Keep that result authoritative for
        # question decomposition and the Provider request; do not let the earlier
        # context-free semantic pass overwrite a short acknowledgement/correction.
        effective_semantics = dialogue_context.get("effective_interpretation")
        if isinstance(effective_semantics, dict) and effective_semantics:
            single_semantics.update(effective_semantics)
            semantic_interpretation.update(effective_semantics)
            if question_sequence and isinstance(question_sequence[0], dict):
                question_sequence[0]["semantic_intent"] = single_semantics.get("primary_intent")
                question_sequence[0]["search_direction"] = single_semantics.get("direction")
                question_sequence[0]["history_request"] = bool(single_semantics.get("history_request"))
                question_sequence[0]["requires_memory"] = bool(single_semantics.get("requires_memory"))
                question_sequence[0]["semantic_reason"] = single_semantics.get("reason")
        if question_sequence:
            question_sequence[0]["dialogue_search"] = _compact_question_search(
                dialogue_context, current_text, single_semantics
            )
        _apr_timing_log(
            "request_question_search", memory_started,
            user_key=_apr_diag_ref(uid),
            dialog_key=_apr_diag_ref(identity.get("dialog_id")),
            message_key=_apr_diag_ref(identity.get("message_id")),
            step_index=question_sequence[0].get("step_index") if question_sequence else 1,
            query_key=_apr_diag_ref(current_text),
            semantic_intent=single_semantics.get("primary_intent"),
            search_direction=single_semantics.get("direction"),
            history_request=bool(dialogue_context.get("history_request")),
            relation=dialogue_context.get("relation"),
            candidates=len(dialogue_context.get("candidates") or []),
            selected_pairs=len(dialogue_context.get("selected_pairs") or []),
            topic_index_count=len(dialogue_context.get("topic_index") or []),
            status="ok",
        )
    else:
        # A complete user message is one memory-index load. Query clauses are then
        # ranked independently and concurrently against that authenticated snapshot.
        # This gives each clause its own relation/anchor without serial DB waits.
        task_plans: list[dict[str, Any]] = []
        turn_requires_history = bool(
            semantic_interpretation.get("requires_memory")
            or semantic_interpretation.get("history_request")
        )
        first_explicit_subject = ""
        requires_snapshot = False
        parent_features = semantic_interpretation.get("features") if isinstance(semantic_interpretation.get("features"), dict) else {}
        archive_snapshot = bool(
            semantic_interpretation.get("history_request")
            or semantic_interpretation.get("history_inventory_request")
            or semantic_interpretation.get("has_explicit_time_window")
            or _text(semantic_interpretation.get("search_scope")).upper() in {
                "ALL_DIALOGUE_HISTORY", "HISTORY_ONLY", "EXPLICIT_HISTORY"
            }
            or _text(semantic_interpretation.get("direction")).upper() == "SEARCH_DIALOGUE_HISTORY"
            or _text(semantic_interpretation.get("topic_reference")).upper() in {"TOPIC_REFERENCE_FRAGMENT", "TOPIC_FRAGMENT"}
            or bool(semantic_interpretation.get("topic_reference_fragment"))
            or bool(parent_features.get("topic_reference_fragment"))
            or (turn_requires_history and len(current_text) >= 45)
        )
        for index, question_item in enumerate(question_sequence):
            search_query = _text(question_item.get("request")) or (
                _text(normalized_sequence[index].get("request"))
                if index < len(normalized_sequence) else _text(current_text)
            )
            inherits_subject = bool(question_item.get("inherits_current_request_subject"))
            if question_item.get("introduces_current_request_subject") and not first_explicit_subject:
                first_explicit_subject = search_query
            task_semantics = {
                "schema": "april_request_semantics_v1",
                "primary_intent": question_item.get("semantic_intent", "NEW_INFORMATION"),
                "direction": question_item.get("search_direction", "ANSWER_NEW_REQUEST"),
                "time_scope": question_item.get("time_scope", "UNSPECIFIED"),
                "topic_reference": question_item.get("topic_reference", "UNSPECIFIED"),
                "requires_memory": False if inherits_subject else question_item.get("requires_memory", False),
                "history_request": False if inherits_subject else question_item.get("history_request", False),
                "topic_reference_fragment": bool(question_item.get("topic_reference_fragment")),
                "history_inventory_request": bool(question_item.get("history_inventory_request")),
                "has_explicit_time_window": bool(question_item.get("has_explicit_time_window")),
                "search_scope": "CURRENT_REQUEST_SUBJECT" if inherits_subject else (
                    "ALL_DIALOGUE_HISTORY" if question_item.get("history_request") else (
                        "TOPIC_OR_ACTIVE_CONTEXT" if question_item.get("requires_memory") else "CURRENT_DIALOGUE"
                    )
                ),
                "relation_hint": "NEW" if inherits_subject else (
                    "HISTORY_LOOKUP" if question_item.get("history_request") else "CONTINUE" if question_item.get("requires_memory") else "NEW"
                ),
                "reason": "pronoun_inherits_subject_from_current_request" if inherits_subject else question_item.get("semantic_reason", ""),
                "features": {},
                "context_signature": question_item.get("context_signature", {}),
                "parent_context_dependency": bool(question_item.get("parent_context_dependency")),
                "parent_intent": question_item.get("parent_intent", ""),
                "inherits_current_request_subject": inherits_subject,
                "user_utc_offset_minutes": user_utc_offset_minutes,
            }
            task_direction = _text(task_semantics.get("direction")).upper()
            task_intent = _text(task_semantics.get("primary_intent")).upper()
            task_topic_reference = _text(task_semantics.get("topic_reference")).upper()
            prior_subject_available = bool(first_explicit_subject and index > 0)
            task_requires_history = bool(
                task_semantics.get("requires_memory")
                or task_semantics.get("history_request")
                or task_semantics.get("parent_context_dependency")
                or task_direction in {"RESUME_OR_RETRIEVE_ACTIVE_TOPIC", "SEARCH_DIALOGUE_HISTORY"}
                or task_intent in {"TOPIC_CONTINUATION", "HISTORY_RECALL", "CONTEXTUAL_FOLLOWUP"}
                or task_topic_reference in {"PREVIOUS_ASSISTANT_ANSWER", "DIALOGUE_HISTORY", "ACTIVE_TOPIC"}
                or (inherits_subject and not prior_subject_available)
            )
            # Preserve the existing full-turn probe on the first clause when the
            # parent classifier is NEW; it catches implicit follow-ups missed by
            # isolated clause classification. Further historical clauses get their
            # own query-specific ranking, but all share one DB snapshot.
            use_turn_level_search = bool(index == 0 and turn_requires_history)
            use_initial_turn_probe = bool(index == 0 and not turn_requires_history)
            needs_memory_search = bool(
                (not inherits_subject or not prior_subject_available)
                and (task_requires_history or use_turn_level_search or use_initial_turn_probe)
            )
            if needs_memory_search:
                requires_snapshot = True
            if any(bool(task_semantics.get(k)) for k in (
                "history_request", "resume_anchor_requested", "history_inventory_request", "has_explicit_time_window"
            )) or bool(task_semantics.get("topic_reference_fragment")) or _text(task_semantics.get("topic_reference")).upper() in {"TOPIC_REFERENCE_FRAGMENT", "TOPIC_FRAGMENT"} or _text(task_semantics.get("search_scope")).upper() in {
                "ALL_DIALOGUE_HISTORY", "HISTORY_ONLY", "EXPLICIT_HISTORY"
            } or (bool(task_semantics.get("requires_memory")) and len(search_query) >= 45):
                archive_snapshot = True
            task_plans.append({
                "index": index,
                "item": question_item,
                "query": search_query,
                "semantics": task_semantics,
                "inherits_subject": inherits_subject,
                "prior_subject_available": prior_subject_available,
                "task_requires_history": task_requires_history,
                "use_turn_level_search": use_turn_level_search,
                "use_initial_turn_probe": use_initial_turn_probe,
                "needs_memory_search": needs_memory_search,
            })

        memory_snapshot: dict[str, Any] | None = None
        rich_shared_context: dict[str, Any] | None = None
        memory_snapshot_error = ""
        rich_memory_turn = bool(search_kwargs.get("has_image") or search_kwargs.get("has_file"))
        if requires_snapshot and not rich_memory_turn:
            try:
                from blocks.state_manager import (
                    _looks_like_saved_artifact_operation,
                    _explicit_render_reference_kind,
                )
                rich_memory_turn = any(
                    _looks_like_saved_artifact_operation(plan["query"])
                    or bool(_explicit_render_reference_kind(plan["query"]))
                    for plan in task_plans if plan["needs_memory_search"]
                )
            except Exception:
                # Conservative: if artifact classification is unavailable, preserve
                # the lossless route by using the rich one-turn retrieval.
                rich_memory_turn = True

        if requires_snapshot and not direct_site_help_turn:
            snapshot_started = time.perf_counter()
            try:
                if rich_memory_turn:
                    # Rich artifact/source matching requires the full selected payload
                    # index. Load it once for the whole utterance, then share that
                    # authenticated result across its clauses instead of reloading N times.
                    rich_shared_context = await asyncio.to_thread(
                        prepare_dialogue_context,
                        uid, current_text,
                        query_interpretation=semantic_interpretation,
                        **search_kwargs,
                    )
                else:
                    from storage import load_dialogue_history_index
                    memory_snapshot = await asyncio.to_thread(
                        load_dialogue_history_index,
                        uid,
                        for_memory_search=True,
                        memory_row_limit=64 if archive_snapshot else 12,
                    )
                    if not isinstance(memory_snapshot, dict) or not memory_snapshot.get("authenticated"):
                        memory_snapshot_error = "memory_snapshot_unavailable_or_unauthenticated"
                        memory_snapshot = None
            except Exception as snapshot_exc:
                memory_snapshot_error = type(snapshot_exc).__name__
                memory_snapshot = None
                rich_shared_context = None
            _apr_timing_log(
                "memory_snapshot_load", snapshot_started,
                user_key=_apr_diag_ref(uid),
                message_key=_apr_diag_ref(identity.get("message_id")),
                rows_loaded=(
                    int(((rich_shared_context or {}).get("search") or {}).get("total_pairs") or 0)
                    if rich_shared_context else len((memory_snapshot or {}).get("rows") or [])
                ),
                archive_lookup=archive_snapshot,
                rich_artifact_search=rich_memory_turn,
                memory_snapshot_available=(memory_snapshot is not None or rich_shared_context is not None),
                error=memory_snapshot_error,
            )

        # Each worker does query-specific ranking and compact serialization against
        # the same read-only rows. A bounded fan-out prevents a long voice utterance
        # from creating an unbounded thread burst; result order remains input order.
        parallel_limit = max(1, min(6, len(task_plans) or 1))
        search_semaphore = asyncio.Semaphore(parallel_limit)

        def _empty_task_context(query_value: str, reason_value: str) -> dict[str, Any]:
            return {
                "window_hours": 12,
                "relation": "NEW",
                "relation_confidence": 0.0,
                "reason": reason_value,
                "active_topic": query_value[:140],
                "selected_pairs": [], "candidates": [], "matches": [],
                "history_topics": [], "topic_index": [], "known_topic_count": 0,
                "history_request": False, "requested_topic_count": 0,
                "topic_table_markdown": "", "anchor": {}, "selected_section": {},
                "explicit_render_reference": {},
                "clarification_needed": False, "clarification_prompt": "",
                "pending_clarification": {}, "clarification_resolution": {},
                "search": {"relation": "NEW", "total_pairs": 0, "candidate_count": 0},
            }

        def _search_one_plan(plan: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
            query_value = plan["query"]
            semantics = plan["semantics"]
            # The first probe searches the complete utterance to avoid isolating ASR
            # fragments such as a misheard product/site name. Other clauses search
            # their own text, so separate topics can select separate memory branches.
            search_text = current_text if (plan["use_turn_level_search"] or plan["use_initial_turn_probe"]) else query_value
            search_semantics = semantics
            if plan["use_turn_level_search"] or plan["use_initial_turn_probe"]:
                semantic_source = semantic_interpretation if turn_requires_history else semantics
                search_semantics = {
                    "schema": "april_request_semantics_v1",
                    "primary_intent": semantic_source.get("primary_intent") or semantics.get("primary_intent"),
                    "direction": semantic_source.get("direction") or semantics.get("direction"),
                    "time_scope": semantic_source.get("time_scope") or semantics.get("time_scope"),
                    "topic_reference": semantic_source.get("topic_reference") or semantics.get("topic_reference"),
                    "requires_memory": bool(turn_requires_history or plan["task_requires_history"]),
                    "history_request": bool(semantic_source.get("history_request") or semantics.get("history_request")),
                    "search_scope": semantic_source.get("search_scope") or semantics.get("search_scope"),
                    "relation_hint": semantic_source.get("relation_hint") or semantics.get("relation_hint"),
                    "reason": semantic_source.get("reason") or semantics.get("reason"),
                    "pragmatic_features": semantic_source.get("pragmatic_features") or semantics.get("pragmatic_features", {}),
                    "features": semantic_source.get("features") or semantics.get("features", {}),
                    "context_signature": semantic_source.get("context_signature") or semantics.get("context_signature", {}),
                    "user_utc_offset_minutes": user_utc_offset_minutes,
                }
            context = prepare_dialogue_context(
                uid, search_text,
                query_interpretation=search_semantics,
                memory_snapshot=memory_snapshot,
                persist_search_state=False,
                **search_kwargs,
            )
            compact = _compact_question_search(context, query_value, semantics)
            return context, compact

        async def _resolve_one_plan(plan: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
            query_value = plan["query"]
            if plan["inherits_subject"] and plan["prior_subject_available"]:
                context = _empty_task_context(first_explicit_subject or query_value, "current_request_subject_inheritance")
                compact = _compact_question_search(context, query_value, plan["semantics"])
                compact.update({
                    "inherits_current_request_subject": True,
                    "status": "not_required",
                    "reason": "pronoun_inherits_subject_from_current_request",
                })
                return context, compact
            if plan["needs_memory_search"]:
                if rich_shared_context is not None:
                    # Preserve the rich artifact source context but create a separate
                    # compact search contract for each decomposed task. The source
                    # context is read-only; compact projections can run concurrently.
                    context = dict(rich_shared_context)
                    async with search_semaphore:
                        compact = await asyncio.to_thread(
                            _compact_question_search, context, query_value, plan["semantics"]
                        )
                    compact["shared_rich_turn_context"] = True
                elif memory_snapshot is None:
                    context = _empty_task_context(query_value, "single_turn_memory_snapshot_unavailable")
                    compact = {
                        "status": "search_error", "relation": "NEW", "confidence": 0.0,
                        "reason": memory_snapshot_error or "memory_snapshot_unavailable",
                        "topic": "", "anchor": {}, "selected_section": {}, "selected_pairs": [],
                        "clarification_needed": False, "clarification_prompt": "", "clarification_options": [],
                    }
                else:
                    try:
                        async with search_semaphore:
                            context, compact = await asyncio.to_thread(_search_one_plan, plan)
                        compact["parallel_snapshot_search"] = True
                    except Exception as search_exc:
                        context = _empty_task_context(query_value, "single_turn_memory_search_failed")
                        compact = {
                            "status": "search_error", "relation": "NEW", "confidence": 0.0,
                            "reason": type(search_exc).__name__, "topic": "", "anchor": {},
                            "selected_section": {}, "selected_pairs": [],
                            "clarification_needed": False, "clarification_prompt": "", "clarification_options": [],
                        }
            else:
                context = _empty_task_context(query_value, "self_contained_new_information_no_history_required")
                compact = _compact_question_search(context, query_value, plan["semantics"])
                compact.update({
                    "status": "not_required",
                    "reason": "self_contained_new_information_no_history_required",
                })
            return context, compact

        batch_started = time.perf_counter()
        task_results = await asyncio.gather(
            *(_resolve_one_plan(plan) for plan in task_plans),
            return_exceptions=True,
        )
        for plan, resolved in zip(task_plans, task_results):
            question_item = plan["item"]
            search_query = plan["query"]
            task_semantics = plan["semantics"]
            if isinstance(resolved, BaseException):
                task_context = _empty_task_context(search_query, "parallel_task_search_failed")
                task_search = {
                    "status": "search_error", "relation": "NEW", "confidence": 0.0,
                    "reason": type(resolved).__name__, "topic": "", "anchor": {},
                    "selected_section": {}, "selected_pairs": [],
                    "clarification_needed": False, "clarification_prompt": "", "clarification_options": [],
                }
            else:
                task_context, task_search = resolved
            if question_item.get("introduces_current_request_subject") and _text(task_context.get("relation")).upper() == "NEW":
                task_context["active_topic"] = search_query[:140]
            question_item["dialogue_search"] = task_search
            question_item["search_query"] = search_query[:500]
            question_contexts.append(task_context)
            _apr_timing_log(
                "request_question_search", batch_started,
                user_key=_apr_diag_ref(uid),
                dialog_key=_apr_diag_ref(identity.get("dialog_id")),
                message_key=_apr_diag_ref(identity.get("message_id")),
                step_index=question_item.get("step_index"),
                query_key=_apr_diag_ref(search_query),
                relation=task_search.get("relation"),
                candidates=len(task_context.get("candidates") or []),
                selected_pairs=len(task_context.get("selected_pairs") or []),
                clarification_needed=bool(task_search.get("clarification_needed")),
                status=task_search.get("status"),
                context_source=(
                    "current_request_subject" if question_item.get("inherits_current_request_subject")
                    else "shared_rich_memory_context" if plan["needs_memory_search"] and rich_shared_context is not None
                    else "parallel_shared_memory_snapshot" if plan["needs_memory_search"] and memory_snapshot is not None
                    else "memory_snapshot_unavailable" if plan["needs_memory_search"]
                    else "current_request_semantics"
                ),
                semantic_intent=task_semantics.get("primary_intent"),
                search_direction=task_semantics.get("direction"),
                history_request=bool(task_context.get("history_request")),
                topic_index_count=len(task_context.get("topic_index") or []),
            )
        _apr_timing_log(
            "parallel_question_search_batch", batch_started,
            user_key=_apr_diag_ref(uid),
            message_key=_apr_diag_ref(identity.get("message_id")),
            task_count=len(task_plans),
            memory_task_count=sum(1 for plan in task_plans if plan["needs_memory_search"]),
            snapshot_rows=(
                int(((rich_shared_context or {}).get("search") or {}).get("total_pairs") or 0)
                if rich_shared_context else len((memory_snapshot or {}).get("rows") or [])
            ),
            rich_artifact_search=rich_memory_turn,
            max_parallel_workers=parallel_limit,
            elapsed_ms=round((time.perf_counter() - batch_started) * 1000, 1),
        )

        # Preserve the established top-level route contract by using the first
        # ordered task as the legacy turn anchor. All other per-task relation and
        # history results travel in REQUEST_SEQUENCE; no second dialogue is made.
        dialogue_context = dict(question_contexts[0] if question_contexts else {})
        # A turn-level continuation can contain a short acknowledgement followed by
        # the real named-topic request. If the acknowledgement was split into its own
        # task, do not let its empty context hide a later, grounded topic-vector match.
        if (
            bool(semantic_interpretation.get("requires_memory"))
            and not bool(semantic_interpretation.get("history_request"))
            and not (dialogue_context.get("selected_pairs") or [])
        ):
            continuation_candidates = []
            for item, context in zip(question_sequence, question_contexts):
                if not isinstance(context, dict) or not (context.get("selected_pairs") or []):
                    continue
                is_continuation = (
                    _text(item.get("semantic_intent")).upper() == "TOPIC_CONTINUATION"
                    or bool(item.get("requires_memory"))
                    or _text(context.get("relation")).upper() == "CONTINUE"
                )
                if is_continuation:
                    continuation_candidates.append((
                        1 if _text(context.get("relation")).upper() == "CONTINUE" else 0,
                        float(context.get("relation_confidence") or 0),
                        len(context.get("selected_pairs") or []),
                        context,
                    ))
            if continuation_candidates:
                continuation_candidates.sort(key=lambda entry: entry[:3], reverse=True)
                dialogue_context = dict(continuation_candidates[0][3])
                _apr_timing_log(
                    "continuation_context_promoted",
                    user_key=_apr_diag_ref(uid),
                    dialog_key=_apr_diag_ref(identity.get("dialog_id")),
                    message_key=_apr_diag_ref(identity.get("message_id")),
                    selected_pairs=len(dialogue_context.get("selected_pairs") or []),
                    relation=dialogue_context.get("relation"),
                    reason=dialogue_context.get("reason"),
                )
        # Keep the legacy first-question anchor, but do not lose history topics when
        # a history-recall item appears later in a compound request.
        history_context = next((ctx for ctx in question_contexts if isinstance(ctx, dict) and ctx.get("history_request")), None)
        if history_context:
            dialogue_context["history_available_for_request"] = True
            # A compound/voice request can split its opening acknowledgement from
            # the actual history question. The first task may have no selected
            # pairs; promote the history task's grounded retrieval into the single
            # top-level provider context instead of forwarding an empty memory.
            dialogue_context["history_request"] = True
            dialogue_context["history_topics"] = list(history_context.get("history_topics") or [])
            dialogue_context["topic_index"] = list(history_context.get("topic_index") or dialogue_context.get("topic_index") or [])
            dialogue_context["selected_pairs"] = list(history_context.get("selected_pairs") or dialogue_context.get("selected_pairs") or [])
            dialogue_context["history_time_search"] = dict(history_context.get("history_time_search") or {})
            dialogue_context["contextual_history_match"] = bool(history_context.get("contextual_history_match") or dialogue_context.get("contextual_history_match"))
            dialogue_context["known_topic_count"] = max(
                int(dialogue_context.get("known_topic_count") or 0),
                int(history_context.get("known_topic_count") or 0),
            )
            dialogue_context["requested_topic_count"] = int(history_context.get("requested_topic_count") or 5)
            dialogue_context["topic_table_markdown"] = _text(history_context.get("topic_table_markdown") or dialogue_context.get("topic_table_markdown"))
        if not dialogue_context:
            # Do not fall back to a whole-message retrieval if one per-question
            # search failed. That could accidentally replace the first task's
            # relation with a mixed CONTINUE/NEW decision. Keep the canonical
            # request alive with an empty, correctly-shaped memory context.
            dialogue_context = {
                "window_hours": 12,
                "relation": "NEW",
                "relation_confidence": 0.0,
                "reason": "per_question_search_unavailable",
                "active_topic": _text(question_sequence[0].get("request")) if question_sequence else current_text,
                "selected_pairs": [],
                "candidates": [],
                "history_topics": [],
                "topic_index": [],
                "known_topic_count": 0,
                "history_request": False,
                "requested_topic_count": 5,
                "topic_table_markdown": "",
                "anchor": {},
                "selected_section": {},
                "clarification_needed": False,
                "clarification_prompt": "",
                "pending_clarification": {},
                "clarification_resolution": {},
                "search": {"relation": "NEW", "total_pairs": 0, "candidate_count": 0},
            }
        # A local stop for one ambiguous subtask would hide every other task. In a
        # compound request, pass the ambiguity within its task entry so Provider can
        # answer the clear tasks and ask only about the unresolved part.
        dialogue_context["clarification_needed"] = False
        dialogue_context["clarification_prompt"] = ""
        dialogue_context["pending_clarification"] = {}
        dialogue_context["request_sequence_count"] = len(question_sequence)

    search_result = dialogue_context.get("search") if isinstance(dialogue_context.get("search"), dict) else {}
    anchor = dialogue_context.get("anchor") if isinstance(dialogue_context.get("anchor"), dict) else {}
    selected_pairs = dialogue_context.get("selected_pairs") or []
    _apr_timing_log(
        "dialogue_context_ready", memory_started, user_key=_apr_diag_ref(uid),
        dialog_key=_apr_diag_ref(identity.get("dialog_id")),
        message_key=_apr_diag_ref(identity.get("message_id")),
        relation=dialogue_context.get("relation"), reason=dialogue_context.get("reason"),
        question_count=len(question_sequence),
        total_pairs=search_result.get("total_pairs"), candidates=search_result.get("candidate_count", len(dialogue_context.get("candidates") or [])),
        selected_pairs=len(selected_pairs), selected_message_keys=[_apr_diag_ref(x.get("message_id")) for x in selected_pairs if isinstance(x, dict) and x.get("message_id")],
        anchor_message_key=_apr_diag_ref(anchor.get("message_id")), topic_index_count=len(dialogue_context.get("topic_index") or []),
        history_request=bool(dialogue_context.get("history_request")),
        history_topics_count=len(dialogue_context.get("history_topics") or []),
    )

    # A follow-up may refer to an image/file from earlier in this conversation.
    # Rehydrate only the assets attached to State Manager's selected anchor/pairs;
    # do not mix older files into NEW requests or when a fresh attachment exists.
    restore_started = time.perf_counter()
    if bool(dialogue_context.get("clarification_needed")):
        # Clarification must be quick and must not restore/load unrelated assets.
        restored_assets = []
    else:
        asset_context = dialogue_context
        if len(question_sequence) > 1:
            for question_item, task_context in zip(question_sequence, question_contexts):
                if (
                    isinstance(task_context, dict)
                    and _text(task_context.get("relation")).upper() == "CONTINUE"
                    and _explicit_prior_asset_reference(question_item.get("request"))
                ):
                    asset_context = task_context
                    break
        visual_context, attachments, file_inputs, file_contents, restored_assets = _restore_selected_assets(
            uid, identity, asset_context, visual_context, attachments, file_inputs, file_contents,
            current_request=current_text,
        )
    _apr_timing_log(
        "selected_asset_restore", restore_started, user_key=_apr_diag_ref(uid),
        restored_assets=len(restored_assets or []), visual_items=len(visual_context or []),
        file_inputs=len(file_inputs or []), file_contents=len(file_contents or []),
    )

    interpretation_started = time.perf_counter()
    # Free now performs the same mandatory pre-response dialogue audit as Premium:
    # current request -> actual latest April answer/active branch -> authenticated
    # history only when the current branch is not a reliable match -> new topic.
    # This is synchronous local analysis; it adds no provider/API call.
    transition_analysis = analyze_dialogue_transition(
        current_request=original or current_text,
        dialogue_context=dialogue_context,
        semantic_interpretation=semantic_interpretation,
    )

    # Reconcile the semantic classifier with the State Manager's selected branch
    # before Interpretation is built. A lexical NEW_INFORMATION result must not
    # override a locally verified same-dialog continuation.
    transition_class = _text(transition_analysis.get("classification")).upper()
    transition_previous = (
        transition_analysis.get("previous_exchange")
        if isinstance(transition_analysis.get("previous_exchange"), dict) else {}
    )
    transition_current = (
        transition_analysis.get("current_request")
        if isinstance(transition_analysis.get("current_request"), dict) else {}
    )
    transition_source_id = _text(transition_previous.get("message_id"))
    transition_same_dialog = bool(transition_previous.get("same_dialog"))
    transition_explicit_switch = bool(transition_current.get("explicit_topic_switch"))
    explicit_history_request = bool(
        semantic_interpretation.get("history_request") or dialogue_context.get("history_request")
    )
    # An explicit history request is an archive-search task, not a request to
    # reactivate the latest branch.  The transition classifier may still find
    # a same-dialog anchor (for example "what were we talking about?"), but
    # routing that request through CONTINUE collapses the history inventory
    # to one active pair and changes the provider's history-retrieval contract.
    # Keep history requests on the historical-search route; selected historical
    # pairs and topic indexes are passed separately as grounded evidence.
    sync_active_branch = should_sync_active_dialogue_branch(
        explicit_history_request=explicit_history_request,
        explicit_topic_switch=transition_explicit_switch,
        transition_class=transition_class,
        same_dialog=transition_same_dialog,
    )
    transition_source_pair: dict[str, Any] = {}

    if sync_active_branch:
        # Keep the exact selected USER↔APRIL source pair at the head of the
        # continuation context. Only this selected pair is marked loss-sensitive;
        # unrelated pairs remain normally compressible.
        selected_for_provider = [
            dict(item) for item in (dialogue_context.get("selected_pairs") or [])
            if isinstance(item, dict)
        ]
        source_pair = next(
            (
                item for item in selected_for_provider
                if transition_source_id and _text(item.get("message_id")) == transition_source_id
            ),
            None,
        )
        if source_pair is None:
            for candidate in (
                dialogue_context.get("anchor"),
                dialogue_context.get("latest_assistant_anchor"),
            ):
                if isinstance(candidate, dict) and (
                    not transition_source_id or _text(candidate.get("message_id")) == transition_source_id
                ):
                    source_pair = dict(candidate)
                    break
        if source_pair is None and transition_source_id:
            # The transition audit still has a bounded, grounded excerpt even if
            # State Manager returned only a topic anchor rather than its full pair.
            source_pair = {
                "message_id": transition_source_id,
                "topic": _text(transition_previous.get("topic"))[:120],
                "user_request": _text(transition_previous.get("user_request"))[:700],
                "assistant_last_message": _text(transition_previous.get("april_answer_excerpt"))[:1800],
                "april_summary": _text(transition_previous.get("april_answer_summary"))[:460],
                "same_dialog": transition_same_dialog,
                "topic_id": _text(transition_previous.get("topic_id"))[:120],
                "branch_id": _text(transition_previous.get("branch_id"))[:120],
                "source_text_origin": "transition_excerpt",
            }

        if isinstance(source_pair, dict) and transition_source_id:
            source_pair = dict(source_pair)
            source_user_text = _text(
                source_pair.get("source_user_text")
                or source_pair.get("user_request")
                or source_pair.get("user")
            )
            source_april_text = _text(
                source_pair.get("source_april_text")
                or source_pair.get("assistant_last_message")
                or source_pair.get("april")
            )
            source_pair.update({
                "preserve_source_text": bool(source_user_text or source_april_text),
                "source_user_text": source_user_text[:1800],
                "source_april_text": source_april_text[:5200],
                "source_user_text_chars": len(source_user_text),
                "source_april_text_chars": len(source_april_text),
                "source_user_text_complete": len(source_user_text) <= 1800,
                "source_april_text_complete": len(source_april_text) <= 5200,
                "source_content_complete": len(source_user_text) <= 1800 and len(source_april_text) <= 5200,
                "source_text_origin": _text(source_pair.get("source_text_origin") or "dialogue_memory")[:40],
                "topic_id": _text(source_pair.get("topic_id") or transition_previous.get("topic_id"))[:120],
                "branch_id": _text(source_pair.get("branch_id") or transition_previous.get("branch_id"))[:120],
                "topic_origin_message_id": _text(
                    source_pair.get("topic_origin_message_id")
                    or source_pair.get("origin_message_id")
                    or transition_source_id
                )[:120],
            })
            source_pair["same_dialog"] = transition_same_dialog
            transition_source_pair = dict(source_pair)
            remaining = [
                item for item in selected_for_provider
                if _text(item.get("message_id")) != transition_source_id
            ]
            # The matched source is the discourse anchor. Keep only a few
            # adjacent selected pairs so source evidence survives the Free budget.
            dialogue_context["selected_pairs"] = [source_pair] + remaining[:4]
            dialogue_context["continuation_source_message_id"] = transition_source_id
            dialogue_context["continuation_source_preserved"] = True

        # Synchronize the relation and semantic direction as one route contract.
        # An explicit request to list/review history remains explicit; otherwise
        # same-dialog branch reactivation is a continuation, not archive browsing.
        dialogue_context["relation"] = "CONTINUE"
        dialogue_context["reason"] = _text(
            dialogue_context.get("reason") or "pre_response_active_branch_match"
        )[:120]
        semantic_interpretation = dict(semantic_interpretation or {})
        if explicit_history_request:
            semantic_interpretation.update({
                "primary_intent": "HISTORY_RECALL",
                "direction": "SEARCH_DIALOGUE_HISTORY",
                "time_scope": semantic_interpretation.get("time_scope") or "ACTIVE_DIALOGUE",
                "topic_reference": semantic_interpretation.get("topic_reference") or "PREVIOUS_DIALOGUE",
                "requires_memory": True,
                "history_request": True,
            })
        else:
            semantic_interpretation.update({
                "primary_intent": "TOPIC_CONTINUATION",
                "direction": "SEARCH_ACTIVE_OR_REFERENCED_TOPIC",
                "time_scope": "ACTIVE_DIALOGUE",
                "topic_reference": "ACTIVE_TOPIC",
                "requires_memory": True,
                "history_request": False,
            })
        semantic_interpretation["relation_hint"] = "CONTINUE"
        semantic_interpretation["search_scope"] = "TOPIC_OR_ACTIVE_CONTEXT"
        semantic_interpretation["pre_response_source_message_id"] = transition_source_id
        semantic_interpretation["pre_response_classification"] = transition_class
        features = semantic_interpretation.get("intent_features")
        if not isinstance(features, dict):
            features = {}
        features.update({
            "continuation_action": True,
            "previous_answer_reference": True,
            "context_dependent_question": True,
        })
        semantic_interpretation["intent_features"] = features
        semantic_interpretation["reason"] = "state_manager_and_latest_answer_route_reconciled"

        # Keep the per-question route in step with the top-level decision.
        for item, task_context in zip(question_sequence, question_contexts):
            if not isinstance(item, dict) or not isinstance(task_context, dict):
                continue
            task_relation = _text(task_context.get("relation")).upper()
            if task_relation != "CONTINUE" and len(question_sequence) > 1:
                continue
            task_semantic = _text(item.get("semantic_intent")).upper()
            item["semantic_intent"] = (
                "HISTORY_RECALL" if explicit_history_request else "TOPIC_CONTINUATION"
            )
            item["search_direction"] = (
                "SEARCH_DIALOGUE_HISTORY" if explicit_history_request
                else "SEARCH_ACTIVE_OR_REFERENCED_TOPIC"
            )
            item["requires_memory"] = True
            item["history_request"] = explicit_history_request
            item["reason"] = "parent_route_reconciled_with_selected_dialogue_branch"
            task_search = item.get("dialogue_search")
            if isinstance(task_search, dict):
                task_search["relation"] = "CONTINUE"
                task_search["semantic_intent"] = item["semantic_intent"]
                task_search["search_direction"] = item["search_direction"]
                task_search["history_request"] = explicit_history_request
                task_search["requires_memory"] = True
                if transition_source_id:
                    task_search["source_message_id"] = transition_source_id

        _apr_timing_log(
            "dialogue_semantics_reconciled",
            user_key=_apr_diag_ref(uid),
            dialog_key=_apr_diag_ref(identity.get("dialog_id")),
            message_key=_apr_diag_ref(identity.get("message_id")),
            classification=transition_class,
            relation=dialogue_context.get("relation"),
            semantic_intent=semantic_interpretation.get("primary_intent"),
            search_direction=semantic_interpretation.get("direction"),
            source_message_key=_apr_diag_ref(transition_source_id),
            selected_pairs=len(dialogue_context.get("selected_pairs") or []),
            source_preserved=bool(dialogue_context.get("continuation_source_preserved")),
            history_request=explicit_history_request,
        )

        # Assets were initially restored before the transition audit. If that
        # audit has now selected a different exact source message, hydrate its
        # files/images once more from that authenticated pair. This closes the
        # ordering gap where dialogue semantics knew the source but Provider was
        # handed only a compact summary and zero file_contents.
        if (
            transition_source_id
            and _is_saved_artifact_replay_request(original or current_text)
            and not any(
                isinstance(item, dict) and _text(item.get("asset_message_id")) == transition_source_id
                for item in (restored_assets or [])
            )
        ):
            replay_visual: list[dict[str, Any]] = []
            replay_attachments: list[dict[str, Any]] = []
            replay_file_inputs: list[dict[str, Any]] = []
            replay_file_contents: list[dict[str, Any]] = []
            replay_context = dict(dialogue_context)
            replay_context["continuation_source_message_id"] = transition_source_id
            replay_visual, replay_attachments, replay_file_inputs, replay_file_contents, replay_meta = _restore_selected_assets(
                uid, identity, replay_context, replay_visual, replay_attachments,
                replay_file_inputs, replay_file_contents,
                current_request=original or current_text,
            )
            def _merge_recalled(target: list[dict[str, Any]], incoming: list[dict[str, Any]], keys: tuple[str, ...]) -> None:
                known = {tuple(_text(item.get(key)) for key in keys) for item in target if isinstance(item, dict)}
                for item in incoming:
                    if not isinstance(item, dict):
                        continue
                    signature = tuple(_text(item.get(key)) for key in keys)
                    if signature not in known:
                        target.append(item)
                        known.add(signature)
            _merge_recalled(visual_context, replay_visual, ("asset_message_id", "filename"))
            _merge_recalled(attachments, replay_attachments, ("asset_message_id", "filename", "kind"))
            _merge_recalled(file_inputs, replay_file_inputs, ("asset_message_id", "filename"))
            _merge_recalled(file_contents, replay_file_contents, ("asset_message_id", "filename"))
            _merge_recalled(restored_assets, replay_meta, ("asset_message_id", "filename", "kind"))
            _apr_timing_log(
                "post_transition_asset_restore",
                user_key=_apr_diag_ref(uid),
                source_message_key=_apr_diag_ref(transition_source_id),
                restored_assets=len(replay_meta or []),
                file_contents=len(replay_file_contents or []),
                file_inputs=len(replay_file_inputs or []),
                visual_items=len(replay_visual or []),
            )

    # Carry the historical-search decision as an explicit cross-layer contract.
    # It must survive even when the transition classifier independently finds a
    # related same-dialog anchor; archive retrieval is not active-branch replay.
    dialogue_context, semantic_interpretation = enforce_history_retrieval_route(
        dialogue_context, semantic_interpretation,
        explicit_history_request=explicit_history_request,
    )
    if explicit_history_request:
        _apr_timing_log(
            "history_route_contract",
            user_key=_apr_diag_ref(uid),
            dialog_key=_apr_diag_ref(identity.get("dialog_id")),
            message_key=_apr_diag_ref(identity.get("message_id")),
            relation=dialogue_context.get("relation"),
            history_request=bool(dialogue_context.get("history_request")),
            selected_pairs=len(dialogue_context.get("selected_pairs") or []),
            history_topics_count=len(dialogue_context.get("history_topics") or []),
            topic_index_count=len(dialogue_context.get("topic_index") or []),
            semantic_intent=semantic_interpretation.get("primary_intent"),
            search_scope=semantic_interpretation.get("search_scope"),
        )

    pre_response_analysis = transition_analysis.setdefault("pre_response_analysis", {})
    if isinstance(pre_response_analysis, dict):
        pre_response_analysis["request_task_count"] = max(1, len(question_sequence))
        pre_response_analysis["request_task_vectors"] = [
            {
                "step_index": item.get("step_index"),
                "request": _text(item.get("request"))[:220],
                "semantic_intent": _text(item.get("semantic_intent"))[:60],
                "relation": _text((item.get("dialogue_search") or {}).get("relation") or "NEW")[:24],
                "history_request": bool((item.get("dialogue_search") or {}).get("history_request")),
                "selected_message_ids": [
                    _text(pair.get("message_id"))[:120]
                    for pair in ((item.get("dialogue_search") or {}).get("selected_pairs") or [])[:3]
                    if isinstance(pair, dict) and _text(pair.get("message_id"))
                ],
            }
            for item in question_sequence[:20] if isinstance(item, dict)
        ]
        pre_response_analysis["routing_order"] = [
            "LATEST_APRIL_ANSWER_AND_ACTIVE_BRANCH",
            "MATCHED_RETAINED_DIALOGUE_BRANCH_WITHIN_EXISTING_FREE_RETENTION",
            "NEW_TOPIC_ONLY_AFTER_CURRENT_AND_ELIGIBLE_RETAINED_BRANCH_MISS",
        ]
        pre_response_analysis["request_vector"] = _text(
            semantic_interpretation.get("primary_intent") or "UNRESOLVED"
        )[:80]
        pre_response_analysis["selected_source_message_id"] = transition_source_id
        pre_response_analysis["active_branch_synchronized"] = bool(sync_active_branch)
    dialogue_context["dialogue_transition_analysis"] = transition_analysis
    # Preserve the compact linkage card emitted by State Manager and enrich it
    # with the independent interpretation result for Provider.
    last_turn_link = dialogue_context.get("last_turn_link")
    if isinstance(last_turn_link, dict):
        last_turn_link["interpretive_classification"] = _text(transition_analysis.get("classification"))[:48]
        last_turn_link["response_strategy"] = _text(transition_analysis.get("response_strategy"))[:48]
        last_turn_link["continuation_summary"] = _text(transition_analysis.get("continuation_summary"))[:760]
    # Public-site lookup is separate from April's private IT Room catalogue.
    # A short follow-up such as "дай ссылку" inherits the selected source request,
    # then re-searches the web instead of reusing an unverified URL from an answer.
    external_web_search_query = ""
    # Resolve a short link-only follow-up against the selected prior USER search
    # before the general lookup detector sees the word "ссылка" and treats it as
    # a brand-new literal query.
    if _is_generic_link_followup(current_text):
        external_web_search_query = _selected_external_web_query(dialogue_context) or current_text[:700]
    elif _looks_like_external_web_lookup(current_text):
        external_web_search_query = current_text[:700]
    external_web_search = bool(external_web_search_query)
    if external_web_search:
        _apr_timing_log(
            "external_web_search_route_selected", None,
            user_key=_apr_diag_ref(uid),
            message_key=_apr_diag_ref(identity.get("message_id")),
            required=True,
            query_chars=len(external_web_search_query),
            inherited_from_selected_dialogue=not _looks_like_external_web_lookup(current_text),
        )

    interpretation_memory = dict(dialogue_context)
    interpretation_memory["dialogue_transition_analysis"] = transition_analysis
    interpretation_memory["restored_assets"] = [
        {key: value for key, value in item.items() if not str(key).startswith("_")}
        for item in (restored_assets or []) if isinstance(item, dict)
    ]
    active_plan_for_request = str(kwargs.get("active_plan") or "free").strip().lower()
    enforce_free_image_edit_policy = active_plan_for_request == "free"
    interpretation = build_interpretation(
        current_request=current_text,
        original_request=original,
        display_language=display_language,
        memory=interpretation_memory,
        attachments=attachments or [],
        visual_context=visual_context or [],
        source_image_reference_available=bool(kwargs.get("source_image_reference_available")),
        restrict_image_edits=enforce_free_image_edit_policy,
        identity=identity,
        semantic_interpretation=semantic_interpretation,
        question_sequence=question_sequence,
    )
    question_sequence = _apply_video_intent_contract(
        interpretation, video_plan, question_sequence, original or current_text,
    )
    if external_web_search:
        _web_intent = interpretation.setdefault("intent", {})
        if isinstance(_web_intent, dict):
            _web_outputs = list(_web_intent.get("requested_outputs") or ["text"])
            for _web_output in ("text", "link"):
                if _web_output not in _web_outputs:
                    _web_outputs.append(_web_output)
            _web_intent["requested_outputs"] = _web_outputs
            _web_intent["wants_links"] = True
            _web_intent["external_web_search_required"] = True
        interpretation["requested_outputs"] = list(_web_intent.get("requested_outputs") or ["text", "link"])
        _web_structure = interpretation.setdefault("request_structure", {})
        if isinstance(_web_structure, dict):
            for _web_step in question_sequence:
                if isinstance(_web_step, dict):
                    _step_outputs = list(_web_step.get("output_types") or ["text"])
                    if "link" not in _step_outputs:
                        _step_outputs.append("link")
                    _web_step["output_types"] = _step_outputs
            _web_structure["question_sequence"] = question_sequence
    # C.World owns physical-world navigation. Resolve route endpoints before media
    # quota reservation so a request for a map is never sent to artistic image
    # generation or the diagram-repair loop. Follow-ups read only selected USER
    # messages from the active dialogue branch, never prior assistant prose.
    world_navigation_plan = None
    try:
        if not external_web_search:
            from blocks.C_WORLD_ROOM import resolve_navigation_plan as _resolve_world_navigation_plan
            _selected_user_pairs = dialogue_context.get("selected_pairs") if isinstance(dialogue_context.get("selected_pairs"), list) else []
            _selected_user_pairs = list(_selected_user_pairs) + [
                item for item in (dialogue_context.get("recent_exchange_window") or []) if isinstance(item, dict)
            ]
            world_navigation_plan = _resolve_world_navigation_plan(original or current_text, _selected_user_pairs)
        if isinstance(world_navigation_plan, dict):
            _world_intent = interpretation.setdefault("intent", {})
            if isinstance(_world_intent, dict):
                _world_intent["wants_image"] = False
                _world_intent["wants_diagram"] = False
                _world_intent["explicit_generation_request"] = False
                _world_intent["task"] = "answer_request"
                _world_intent["requested_outputs"] = ["text", "link"]
                _world_intent["image_generation_blocked"] = True
                _world_intent["image_output_permission"] = False
            _world_capabilities = interpretation.get("routing_capabilities")
            if not isinstance(_world_capabilities, list):
                _world_capabilities = []
            for _world_capability in ("maps", "directions", "route_planning", "navigation", "places_search"):
                if _world_capability not in _world_capabilities:
                    _world_capabilities.append(_world_capability)
            interpretation["routing_capabilities"] = _world_capabilities
            interpretation["requested_outputs"] = ["text", "link"]
            interpretation["visual"] = {"generation_required": False, "operation": "none", "source": "C_WORLD_ROOM"}
            _apr_timing_log(
                "world_navigation_intent_resolved", None,
                kind=_text(world_navigation_plan.get("kind")),
                endpoints_present=bool(world_navigation_plan.get("origin") and world_navigation_plan.get("destination")),
                followup=bool(world_navigation_plan.get("followup")),
                image_generation_suppressed=True,
                diagram_repair_suppressed=True,
            )
    except Exception as _world_plan_error:
        _apr_timing_log("world_navigation_intent_unavailable", None, error=type(_world_plan_error).__name__)
    # C_IT_ROOM is the deterministic source for April's own interface map.
    # It supplies private route/control knowledge; the user gets a localized
    # function explanation and, when available, a sanitized GalleryBlock example.
    # A diagram remains subject to Interpretation's explicit output allow-list.
    if not external_web_search:
        try:
            from blocks.C_IT_ROOM import prepare_site_help_interpretation as _prepare_site_help_interpretation
            _prepare_site_help_interpretation(interpretation, current_text, question_sequence, dialogue_context)
        except Exception as _site_interpretation_error:
            _apr_timing_log("site_help_interpretation_unavailable", None, error=type(_site_interpretation_error).__name__)

    # Bind the user's preferred display name to the already-authenticated ID.
    # This is prompt metadata only: it does not alter stored message text,
    # dialogue identity, history, or the canonical chat route.
    user_display_name = _text(kwargs.get("user_display_name"))[:80]
    if user_display_name:
        identity_context = interpretation.setdefault("identity", {})
        if isinstance(identity_context, dict):
            identity_context["display_name"] = user_display_name

    request_structure = interpretation.setdefault("request_structure", {})
    request_structure["question_sequence"] = question_sequence
    request_structure["answer_sequence_in_order"] = True
    request_structure["question_search_engine"] = "state_manager_per_question_semantic_v3_last_answer_relation"
    # Finalize the common request/scene contract only after dialogue arbitration.
    # This keeps Free and Premium aligned when the memory engine reclassifies a
    # clarification as a continuation of the active exchange.
    try:
        _refresh_scene_intent_contract = _interpretation_identity.refresh_scene_intent_contract
        _input_modalities = ["text"]
        if has_voice_input:
            _input_modalities.append("voice_transcript")
        if visual_context:
            _input_modalities.append("image")
        if file_inputs or file_contents:
            _input_modalities.append("file")
        _refresh_scene_intent_contract(
            semantic_interpretation, original or current_text,
            dialogue_relation=_text(dialogue_context.get("relation") or semantic_interpretation.get("relation_hint") or "NEW"),
            task_count=len(question_sequence),
            requested_outputs=(
                (interpretation.get("intent") or {}).get("requested_outputs")
                if isinstance(interpretation.get("intent"), dict)
                else ["text"]
            ),
            input_modalities=_input_modalities,
        )
    except Exception as _scene_contract_refresh_error:
        _apr_timing_log(
            "request_scene_contract_refresh_failed", None,
            error=type(_scene_contract_refresh_error).__name__,
        )
    request_structure["semantic_interpretation"] = semantic_interpretation
    request_structure["semantic_interpretation_version"] = "april_request_semantics_v1"
    request_structure["dialogue_route_reconciled"] = bool(sync_active_branch)
    request_structure["dialogue_transition_analysis"] = transition_analysis
    request_structure["dialogue_transition_analysis_version"] = "april_dialogue_transition_v1"
    request_structure["last_turn_link"] = dict(dialogue_context.get("last_turn_link") or {})
    request_structure["question_search_count"] = len(question_sequence)
    request_structure["question_relations"] = [
        {
            "step_index": item.get("step_index"),
            "relation": (item.get("dialogue_search") or {}).get("relation", "NEW"),
            "topic": (item.get("dialogue_search") or {}).get("topic", ""),
            "confidence": (item.get("dialogue_search") or {}).get("confidence", 0.0),
        }
        for item in question_sequence
    ]
    _apr_timing_log(
        "dialogue_transition_analysis_ready",
        user_key=_apr_diag_ref(uid),
        dialog_key=_apr_diag_ref(identity.get("dialog_id")),
        message_key=_apr_diag_ref(identity.get("message_id")),
        classification=transition_analysis.get("classification"),
        response_strategy=transition_analysis.get("response_strategy"),
        source_message_key=_apr_diag_ref((transition_analysis.get("previous_exchange") or {}).get("message_id")),
        latest_answer_match=bool((transition_analysis.get("alignment") or {}).get("latest_answer_match")),
        latest_answer_expects_user_input=bool((transition_analysis.get("alignment") or {}).get("latest_answer_expects_user_input")),
        history_branch_selected=bool((transition_analysis.get("pre_response_analysis") or {}).get("history_branch_selected")),
        request_task_count=len(question_sequence),
    )
    _apr_timing_log(
        "interpretation_ready", interpretation_started,
        relation=(interpretation.get("dialogue") or {}).get("relation"),
        task=(interpretation.get("intent") or {}).get("task"),
        requested_outputs=(interpretation.get("intent") or {}).get("requested_outputs"),
        question_sequence_count=len(((interpretation.get("request_structure") or {}).get("question_sequence") or [])),
        semantic_intent=semantic_interpretation.get("primary_intent"),
        search_direction=semantic_interpretation.get("direction"),
        history_request=bool(semantic_interpretation.get("history_request")),
    )

    intent_policy_pre_provider = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
    image_edit_restricted_pre_provider = bool(
        enforce_free_image_edit_policy and intent_policy_pre_provider.get("image_edit_restricted")
    )
    free_media_edit_restricted = bool(image_edit_restricted_pre_provider)
    free_image_edit_reserved = False
    free_media_limit_reached = False
    image_generation_reserved = False

    # Free can edit an existing source image only by consuming a referral bonus.
    # The normal Free pack remains reserved for analysis and new-image generation.
    if image_edit_restricted_pre_provider and visual_context:
        edit_reservation = reserve_free_media_units(
            uid, identity["message_id"], 1, "image_edit"
        )
        if edit_reservation.get("allowed"):
            free_image_edit_reserved = bool(edit_reservation.get("tracked", False))
            intent_policy_pre_provider["image_edit_restricted"] = False
            intent_policy_pre_provider["task"] = "edit_image"
            intent_policy_pre_provider["wants_image"] = True
            intent_policy_pre_provider["explicit_generation_request"] = False
            intent_policy_pre_provider["image_edit_instruction"] = original or current_text
            intent_policy_pre_provider["image_edit_requested"] = True
            intent_policy_pre_provider["image_operation"] = "edit"
            intent_policy_pre_provider["source_image_available"] = True
            intent_policy_pre_provider["image_output_permission"] = True
            intent_policy_pre_provider["image_generation_blocked"] = False
            intent_policy_pre_provider["free_image_edit_bonus_authorized"] = True
            intent_policy_pre_provider["free_image_edit_bonus_units"] = 1
            intent_policy_pre_provider["free_image_edit_bonus_operation"] = "image_edit"
            intent_policy_pre_provider["requested_outputs"] = list(dict.fromkeys(
                list(intent_policy_pre_provider.get("requested_outputs") or ["text"]) + ["image"]
            ))
            interpretation.setdefault("visual", {})
            if isinstance(interpretation.get("visual"), dict):
                interpretation["visual"]["generation_required"] = True
                interpretation["visual"]["operation"] = "edit"
            image_edit_restricted_pre_provider = False
            free_media_edit_restricted = False
            _apr_timing_log(
                "free_image_edit_bonus_reserved", None,
                user_key=_apr_diag_ref(uid),
                message_key=_apr_diag_ref(identity.get("message_id")),
                bonus_units=int(edit_reservation.get("bonus_units") or 0),
            )
        else:
            _apr_timing_log(
                "free_image_edit_referral_bonus_unavailable", None,
                user_key=_apr_diag_ref(uid),
                message_key=_apr_diag_ref(identity.get("message_id")),
                reason=str(edit_reservation.get("error_code") or "FREE_IMAGE_EDIT_BONUS_REQUIRED"),
            )

    selected_rooms = _select_rooms(interpretation)
    if external_web_search:
        # Public website lookup is an OpenAI web_search task, never April's own
        # interface knowledge room or a local/world navigation shortcut.
        selected_rooms = [
            room for room in selected_rooms
            if _text(room.get("room_id") or room.get("id") or room.get("name")).upper() not in {"IT_ROOM", "C_IT_ROOM", "CIT_ROOM"}
        ]
    render_plan = _renderer_plan(interpretation, selected_rooms)

    identity["flow_id"] = _text(identity["flow_id"])
    request_build_started = time.perf_counter()
    request = MachineRequest(
        request_id=identity["flow_id"] or str(uuid.uuid4()),
        goal="answer_user_request",
        intent={
            **interpretation,
            "interpretation_id": identity["interpretation_id"],
        },
        conversation={
            "conversation_id": identity["conversation_id"],
            "dialog_id": identity["dialog_id"],
            "message_id": identity["message_id"],
            "current_request": original,
            "resolved_request": current_text,
            "display_language": display_language,
        },
        memory={
            "window_hours": 12,
            "relation": dialogue_context["relation"],
            "relation_confidence": dialogue_context["relation_confidence"],
            "retrieval_profile": dict(dialogue_context.get("retrieval_profile") or {}),
            "selected_pairs": (
                dialogue_context.get("selected_pairs") or []
                if (dialogue_context.get("relation") == "CONTINUE" or dialogue_context.get("history_request") or dialogue_context.get("contextual_history_match"))
                else []
            ),
            # Search candidates/full trace stay internal. Pass only the ranked
            # relevant topic index on a semantic hit, or the broader index for explicit history overview.
            "selected_section": (
                dialogue_context.get("selected_section") or {}
                if (dialogue_context.get("relation") == "CONTINUE" or dialogue_context.get("history_request") or dialogue_context.get("contextual_history_match"))
                else {}
            ),
            "clarification_needed": bool(dialogue_context.get("clarification_needed")),
            "pending_clarification": dialogue_context.get("pending_clarification") or {},
            "clarification_resolution": dialogue_context.get("clarification_resolution") or {},
            "history_topics": (dialogue_context.get("history_topics") or []) if dialogue_context.get("history_request") else [],
            "history_time_search": dialogue_context.get("history_time_search") or {},
            "topic_index": (dialogue_context.get("topic_index") or []) if (dialogue_context.get("history_request") or dialogue_context.get("contextual_history_match") or dialogue_context.get("relation") == "CONTINUE") else [],
            "known_topic_count": int(dialogue_context.get("known_topic_count") or 0) if (dialogue_context.get("history_request") or dialogue_context.get("contextual_history_match")) else 0,
            "contextual_history_match": bool(dialogue_context.get("contextual_history_match")),
            "history_request": bool(dialogue_context.get("history_request")),
            "requested_topic_count": int(dialogue_context.get("requested_topic_count") or 5) if dialogue_context.get("history_request") else 0,
            "topic_table_markdown": (dialogue_context.get("topic_table_markdown") or "") if dialogue_context.get("history_request") else "",
            "anchor": (
                dialogue_context.get("anchor") or {}
                if (dialogue_context.get("relation") == "CONTINUE" or dialogue_context.get("history_request"))
                else {}
            ),
            # A compact, authenticated ten-exchange comparison ledger lets the
            # provider understand which recent answer/branch was matched. It is
            # secondary to the exact selected artifact values and is compressed first.
            "recent_exchange_window": dialogue_context.get("recent_exchange_window") or [],
            "recent_branch_anchor": dialogue_context.get("recent_branch_anchor") or {},
            "restored_assets": restored_assets,
        },
        visual_context={
            "items": visual_context or [],
            "has_input_images": bool(visual_context),
        },
        available_tools=[r.room_id for r in list_registered_rooms()],
        requested_outputs=list(
            (interpretation.get("intent") or {}).get("requested_outputs") or ["text"]
        ),
        required_competencies=[
            cap
            for room in selected_rooms
            for cap in room.get("capabilities", [])
        ],
        required_artifacts=list(
            (interpretation.get("intent") or {}).get("requested_outputs") or ["text"]
        ),
        routing={
            "single_route": True,
            "canonical_route": CANONICAL_ROUTE,
            "processor_version": PROCESSOR_VERSION,
            "flow_id": identity["flow_id"],
            "dialog_id": identity["dialog_id"],
            "conversation_id": identity["conversation_id"],
            "message_id": identity["message_id"],
            "interpretation_id": identity["interpretation_id"],
            "selected_rooms": selected_rooms,
            "render_plan": render_plan,
            "external_web_search": external_web_search,
            "web_search_required": external_web_search,
            "web_search_query": external_web_search_query,
            "web_search_context": (
                f"The current user message is: {_text(current_text)[:180]}. "
                f"The selected original public-web request is: {external_web_search_query[:700]}. "
                "Search for that original subject and return actual source URLs; do not reuse guessed or prior unverified URLs."
            ) if external_web_search else "",
            "provider_context_plan": {
                "relation": dialogue_context["relation"],
                "current_request": current_text,
                "selected_dialogue_chain": (
                    dialogue_context.get("selected_pairs") or []
                    if (dialogue_context.get("relation") == "CONTINUE" or dialogue_context.get("history_request"))
                    else []
                ),
                "selected_section": (
                    dialogue_context.get("selected_section") or {}
                    if (dialogue_context.get("relation") == "CONTINUE" or dialogue_context.get("history_request"))
                    else {}
                ),
                "clarification_needed": bool(dialogue_context.get("clarification_needed")),
                "pending_clarification": dialogue_context.get("pending_clarification") or {},
                "clarification_resolution": dialogue_context.get("clarification_resolution") or {},
                "history_topics": (dialogue_context.get("history_topics") or []) if dialogue_context.get("history_request") else [],
                "history_time_search": dialogue_context.get("history_time_search") or {},
                "topic_index": (dialogue_context.get("topic_index") or []) if dialogue_context.get("history_request") else [],
                "known_topic_count": int(dialogue_context.get("known_topic_count") or 0) if dialogue_context.get("history_request") else 0,
                "history_request": bool(dialogue_context.get("history_request")),
                "requested_topic_count": int(dialogue_context.get("requested_topic_count") or 5) if dialogue_context.get("history_request") else 0,
                "topic_table_markdown": (dialogue_context.get("topic_table_markdown") or "") if dialogue_context.get("history_request") else "",
                "anchor": (
                    dialogue_context.get("anchor") or {}
                    if (dialogue_context.get("relation") == "CONTINUE" or dialogue_context.get("history_request"))
                    else {}
                ),
                "restored_assets": restored_assets,
                # Always carry the literal current request in the structured chain.
                # This field is active as a topic switch only for NEW dialogue.
                "new_dialogue_request": original or current_text,
                "new_dialogue_active": (
                    dialogue_context["relation"] == "NEW"
                    and not dialogue_context.get("history_request")
                ),
                "context": {
                    "active_topic": dialogue_context["active_topic"],
                    "reason": dialogue_context["reason"],
                    "confidence": dialogue_context["relation_confidence"],
                    "anchor_topic": (dialogue_context.get("anchor") or {}).get("topic", ""),
                },
                "mcdowell": {
                    "always": True,
                    "required": True,
                    "role": "presentation_and_render_layout",
                },
                "katex": {
                    "required_for_math": True,
                    "renderer": "FormulaRenderer",
                },
                "provider_policy": {
                    "output_limit": 8000,
                    "provider_calls_per_turn": 0 if dialogue_context.get("clarification_needed") else 1,
                    "local_clarification_allowed": True,
                    "retry_count": 0,
                    "question_sequence_required": True,
                },
            },
        },
        constraints={
            "display_language": display_language,
            "provider_output_language": display_language,
            "internal_language": "en",
            "single_route": True,
            "no_legacy_route": True,
            "structured_response": True,
            "context_always_present": True,
            "mcdowell_always_present": True,
            "katex_required_for_math": True,
            "provider_calls_per_turn": 0 if dialogue_context.get("clarification_needed") else 1,
            "provider_retry_count": 0,
            "local_clarification_allowed": True,
            "input_modalities": (interpretation.get("input") or {}).get("modalities", []),
        },
    )
    # This executor handles non-Premium accounts. Pass only a server-resolved plan
    # snapshot to IT Room so gallery selection never assumes a Free layout for a
    # different non-Premium tier (for example, Lite).
    try:
        _authenticated_ui_plan = _text(get_user_plan(uid) or "free").strip().lower()
    except Exception:
        _authenticated_ui_plan = "unknown"
    if _authenticated_ui_plan not in {"free", "premium", "basic", "inactive", "expired"}:
        _authenticated_ui_plan = "unknown"
    # Always consult C_IT_ROOM for the current user turn, even when another render
    # room was selected. Site help is a knowledge lookup, not a mutually exclusive
    # renderer choice; this fixes missing map context for simple voice questions.
    if isinstance(request.routing, dict):
        request.routing["authenticated_plan"] = _authenticated_ui_plan
    if isinstance(request.constraints, dict):
        request.constraints["authenticated_plan"] = _authenticated_ui_plan
    if not external_web_search:
        try:
            from blocks.C_IT_ROOM import (
                build_machine_contribution as _build_it_room_contribution,
                apply_active_site_ui_context_to_machine_request as _apply_site_ui_context_anchor,
            )
            _apply_site_ui_context_anchor(request)
            _it_contribution = _build_it_room_contribution(request)
            _it_context = _it_contribution.get("knowledge_context") if isinstance(_it_contribution, dict) else None
            if isinstance(_it_context, dict) and _it_context.get("site_help_requested"):
                request.routing["site_help_requested"] = True
                _it_context["response_guidance"] = list(_it_contribution.get("prompt_fragments") or [])
                request.routing["room_knowledge_context"] = {"it": _it_context}
                _apr_timing_log(
                    "it_room_context_ready", None,
                    provider_handoff=True,
                    guidance_items=len(_it_context["response_guidance"]),
                    context_keys=len(_it_context),
                )
        except Exception as _room_context_error:
            _apr_timing_log("room_knowledge_context_unavailable", None, error=type(_room_context_error).__name__)
    if isinstance(world_navigation_plan, dict):
        try:
            from blocks.C_WORLD_ROOM import build_machine_contribution as _build_world_room_contribution
            _world_contribution = _build_world_room_contribution(request, plan=world_navigation_plan)
            _world_context = _world_contribution.get("knowledge_context") if isinstance(_world_contribution, dict) else None
            if isinstance(_world_context, dict):
                _world_context = dict(_world_context)
                _world_context["response_guidance"] = list(_world_contribution.get("prompt_fragments") or [])
                _existing_room_context = request.routing.get("room_knowledge_context")
                _merged_room_context = dict(_existing_room_context) if isinstance(_existing_room_context, dict) else {}
                _merged_room_context["world"] = _world_context
                request.routing["room_knowledge_context"] = _merged_room_context
                request.routing["world_navigation_requested"] = True
                request.routing["world_navigation_plan"] = world_navigation_plan
        except Exception as _world_room_error:
            _apr_timing_log("world_room_context_unavailable", None, error=type(_world_room_error).__name__)

    if _text(video_plan.get("action")).lower() != "none":
        room_context = request.routing.get("room_knowledge_context") if isinstance(request.routing.get("room_knowledge_context"), dict) else {}
        room_context["C_VIDEO"] = {
            "action": _text(video_plan.get("action")),
            "execution_owner": "C_VIDEO",
            "required_renderer": "VideoBlock" if _text(video_plan.get("action")) in {"generate", "edit"} else "MessageTextBlock",
            "generation_guidance": (
                "C_VIDEO is the real execution room for this request. The executor will invoke it and attach the actual MP4. "
                "Do not claim that April cannot create video, do not replace execution with a prompt-only suggestion, "
                "and do not invent a completed result before C_VIDEO returns a valid MP4. Preserve the full user scene, action, style, duration and audio direction."
            ) if _text(video_plan.get("action")) in {"generate", "edit"} else "",
            "video_scene_contract": (interpretation.get("request_structure") or {}).get("video_scene_contract", {}),
        }
        request.routing["room_knowledge_context"] = room_context

    _apr_timing_log("machine_request_build", request_build_started,
        relation=dialogue_context.get("relation"), selected_pairs=len(dialogue_context.get("selected_pairs") or []),
        candidates=len(dialogue_context.get("candidates") or []), input_chars=len(current_text),
        request_id_key=_apr_diag_ref(getattr(request, "request_id", "")))
    request.fiber.identity.user_id = uid
    # Search index is deliberately separate from binary storage. It contains a
    # bounded source preview, exact filenames/roles and the message ID used to
    # restore original bytes. Historical binary sidecars are no longer persisted.
    request_metadata_started = time.perf_counter()
    attachment_index: list[dict[str, Any]] = []
    for item in (attachments or []):
        if not isinstance(item, dict):
            continue
        attachment_index.append({
            "filename": _text(item.get("filename"))[:200],
            "kind": _text(item.get("kind") or "file"),
            "mime_type": _text(item.get("mime_type") or item.get("content_type"))[:100],
            "asset_role": _text(item.get("asset_role") or "user_input"),
            "asset_message_id": _text(item.get("asset_message_id") or identity["message_id"]),
            "source_type": _text(item.get("source_type"))[:100],
            "analysis_summary": _text(item.get("analysis_summary"))[:1200],
            "analysis_key_details": item.get("analysis_key_details") if isinstance(item.get("analysis_key_details"), list) else [],
            "recalled_from_memory": bool(item.get("recalled_from_memory")),
            "requires_original_analysis": bool(item.get("requires_original_analysis")),
            "source_bytes_attached": (
                bool(item.get("requires_original_analysis"))
                if item.get("recalled_from_memory")
                else (_text(item.get("kind")).lower() in {"image", "text_file"} or bool(item.get("provider_readable", True)))
            ),
        })
    for item in (file_contents or []):
        if not isinstance(item, dict):
            continue
        attachment_index.append({
            "filename": _text(item.get("filename") or "file")[:200],
            "kind": "text_file",
            "mime_type": _text(item.get("mime_type") or "text/plain")[:100],
            "asset_role": _text(item.get("asset_role") or "user_input"),
            "asset_message_id": _text(item.get("asset_message_id") or identity["message_id"]),
            "content_preview": _text(item.get("content"))[:4500],
            "reader_truncated": bool(item.get("reader_truncated", False)),
            "source_chars": int(item.get("source_chars") or len(_text(item.get("content")))),
            "summary": _text(item.get("analysis_summary"))[:1200],
            "analysis_summary": _text(item.get("analysis_summary"))[:1200],
            "analysis_key_details": item.get("analysis_key_details") if isinstance(item.get("analysis_key_details"), list) else [],
            "recalled_from_memory": bool(item.get("recalled_from_memory")),
            "requires_original_analysis": bool(item.get("requires_original_analysis", True)),
            "source_bytes_attached": True,
        })
    for item in (visual_context or []):
        if not isinstance(item, dict):
            continue
        attachment_index.append({
            "filename": _text(item.get("filename") or "image")[:200],
            "kind": "image",
            "mime_type": _text(item.get("mime_type") or "image/*")[:100],
            "asset_role": _text(item.get("asset_role") or "user_input"),
            "asset_message_id": _text(item.get("asset_message_id") or identity["message_id"]),
            "source_type": _text(item.get("source_type") or "image")[:100],
            "analysis_summary": _text(item.get("analysis_summary"))[:1200],
            "analysis_key_details": item.get("analysis_key_details") if isinstance(item.get("analysis_key_details"), list) else [],
            "recalled_from_memory": bool(item.get("recalled_from_memory")),
            "requires_original_analysis": bool(item.get("requires_original_analysis")),
            "source_bytes_attached": not bool(item.get("recalled_from_memory")) or bool(item.get("requires_original_analysis")),
        })
    unique_index: list[dict[str, Any]] = []
    index_by_asset_key: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for item in attachment_index:
        asset_key = (
            _text(item.get("asset_message_id")),
            _text(item.get("filename")),
            _text(item.get("asset_role")),
            _text(item.get("kind")),
        )
        existing = index_by_asset_key.get(asset_key)
        if existing is None:
            existing = dict(item)
            index_by_asset_key[asset_key] = existing
            unique_index.append(existing)
        else:
            # Merge rather than discard the richer text-file entry: attachment
            # metadata is appended before the decoded text preview by design.
            for key, value in item.items():
                if value not in (None, "", [], {}):
                    existing[key] = value
    attachment_index = unique_index[:12]
    attachment_refs = [
        {key: item.get(key) for key in ("filename", "kind", "mime_type", "asset_role", "asset_message_id", "source_type", "size_bytes") if item.get(key) is not None}
        for item in attachment_index
    ]

    request.metadata = {
        "identity": identity,
        "interpretation": interpretation,
        "attachments": attachments or [],
        "attachment_index": attachment_index,
        # Raw file_data is request-scoped only. It is consumed by Provider and
        # is deliberately excluded from structured_request/DB persistence below.
        "file_inputs": [
            {
                "filename": _text(item.get("filename") or "file"),
                "mime_type": _text(item.get("mime_type") or "application/octet-stream"),
                "size_bytes": int(item.get("size_bytes") or 0),
                "file_data": _text(item.get("file_data")),
                "asset_role": _text(item.get("asset_role") or "user_input"),
                "asset_message_id": _text(item.get("asset_message_id")),
                "analysis_summary": _text(item.get("analysis_summary"))[:1200],
                "analysis_key_details": item.get("analysis_key_details") if isinstance(item.get("analysis_key_details"), list) else [],
            }
            for item in file_inputs
        ],
        "file_contents": [
            {
                "filename": _text(item.get("filename") or "file"),
                "mime_type": _text(item.get("mime_type") or "text/plain"),
                "size_bytes": int(item.get("size_bytes") or 0),
                "content": _text(item.get("content")),
                "reader_truncated": bool(item.get("reader_truncated", False)),
                "source_chars": int(item.get("source_chars") or len(_text(item.get("content")))),
                "asset_role": _text(item.get("asset_role") or "user_input"),
                "asset_message_id": _text(item.get("asset_message_id")),
                "analysis_summary": _text(item.get("analysis_summary"))[:1200],
                "analysis_key_details": item.get("analysis_key_details") if isinstance(item.get("analysis_key_details"), list) else [],
            }
            for item in file_contents
        ],
        "translation": translation or {},
    }
    _apr_timing_log("request_metadata_ready", request_metadata_started,
        attachment_index_count=len(attachment_index), visual_items=len(visual_context or []),
        file_inputs_count=len(file_inputs or []), file_contents_count=len(file_contents or []),
        file_content_chars=sum(len(_text(x.get("content"))) for x in (file_contents or []) if isinstance(x, dict)))

    # Reserve the Free image-generation unit only after the request/scene has
    # been assembled, but strictly BEFORE any Provider call. This keeps failures
    # during local request construction from stranding a quota reservation.
    if bool(intent_policy_pre_provider.get("wants_image")) and not image_edit_restricted_pre_provider and not free_image_edit_reserved:
        active_plan_for_quota = str(get_user_plan(uid) or "free").strip().lower()
        if active_plan_for_quota == "free":
            quota_reservation = reserve_free_media_units(uid, identity["message_id"], 1, "generation")
            if not quota_reservation.get("allowed"):
                free_media_limit_reached = True
                _apr_timing_log(
                    "image_generation_blocked_before_provider", None,
                    reason=str(quota_reservation.get("error_code") or "FREE_MEDIA_LIMIT_REACHED"),
                    user_key=_apr_diag_ref(uid),
                    message_key=_apr_diag_ref(identity.get("message_id")),
                )
            else:
                image_generation_reserved = bool(
                    quota_reservation.get("tracked") and not quota_reservation.get("already_reserved")
                )

    provider_started = time.perf_counter()
    world_navigation_result = None
    if image_edit_restricted_pre_provider:
        local_notice = _localized_free_image_edit_notice(restriction_language)
        provider_packet = _local_text_provider_packet(
            local_notice,
            identity,
            metadata={"free_media_edit_restricted": True, "local_policy_response": True},
        )
        provider_ms = 0.0
        _apr_timing_log(
            "image_edit_restriction_response_local", provider_started,
            provider_calls=0,
            user_key=_apr_diag_ref(uid),
            message_key=_apr_diag_ref(identity.get("message_id")),
        )
    elif free_image_edit_reserved:
        processing_language_key = _text(restriction_language).lower().replace("_", "-").split("-", 1)[0]
        if processing_language_key == "uk":
            processing_language_key = "ua"
        processing_notice = {
            "ru": "Обрабатываю исходное изображение и вношу только запрошенное изменение.",
            "ua": "Обробляю вихідне зображення та вношу лише запитану зміну.",
            "en": "I’m editing the source image and applying only the requested change.",
            "es": "Estoy editando la imagen original y aplicando únicamente el cambio solicitado.",
            "de": "Ich bearbeite das Originalbild und nehme nur die gewünschte Änderung vor.",
            "fr": "Je modifie l’image source en appliquant uniquement le changement demandé.",
            "it": "Sto modificando l’immagine originale applicando solo la modifica richiesta.",
            "pl": "Edytuję obraz źródłowy i wprowadzam wyłącznie żądaną zmianę.",
            "pt": "Estou a editar a imagem original e a aplicar apenas a alteração solicitada.",
            "nl": "Ik bewerk de oorspronkelijke afbeelding en voer alleen de gevraagde wijziging door.",
        }.get(processing_language_key, "I’m editing the source image and applying only the requested change.")
        provider_packet = _local_text_provider_packet(
            processing_notice,
            identity,
            metadata={"free_image_edit_bonus_reserved": True, "local_policy_response": True},
        )
        provider_ms = 0.0
        _apr_timing_log(
            "free_image_edit_bonus_processing_local", provider_started,
            provider_calls=0,
            user_key=_apr_diag_ref(uid),
            message_key=_apr_diag_ref(identity.get("message_id")),
        )
    elif free_media_limit_reached:
        local_notice = _localized_free_media_limit_notice(restriction_language)
        provider_packet = _local_text_provider_packet(
            local_notice,
            identity,
            metadata={"free_media_limit_reached": True, "local_policy_response": True},
        )
        provider_ms = 0.0
        _apr_timing_log(
            "image_generation_limit_response_local", provider_started,
            provider_calls=0,
            user_key=_apr_diag_ref(uid),
            message_key=_apr_diag_ref(identity.get("message_id")),
        )
    elif bool(dialogue_context.get("clarification_needed")):
        # This is a deterministic UI-facing clarification, not a provider fallback.
        # The original request and options are persisted in dialogue_memory_record,
        # so the user's next reply resolves this exact question without losing intent.
        clarification_answer = _text(dialogue_context.get("clarification_prompt"))
        pending = dict(dialogue_context.get("pending_clarification") or {})
        if not clarification_answer:
            clarification_answer = "Уточните, пожалуйста, какой именно раздел продолжить. Исходный запрос сохранён."
        topic_name = _text(pending.get("active_topic") or dialogue_context.get("active_topic")) or "Тема диалога"
        memory_record = {
            "topic": topic_name[:140],
            "summary": "Ожидается уточнение выбранного раздела; исходный запрос сохранён без потери намерения пользователя.",
            "sections": [],
            "entities": [],
            "pending_clarification": pending,
        }
        provider_packet = {"machine_response": {
            "answer": clarification_answer,
            "content": clarification_answer,
            "summary": "Уточнение раздела для продолжения диалога.",
            "render_blocks": [{
                "type": "text",
                "renderer": get_web_renderer_registration("text").get("renderer", "MessageTextBlock"),
                "viewer": get_web_renderer_registration("text").get("viewer", "MessageTextBlock"),
                "content": clarification_answer,
            }],
            "artifacts": [],
            "metadata": {
                "identity": identity,
                "dialogue_memory_record": memory_record,
                "local_clarification": True,
                "provider_calls": 0,
            },
            "internal_answer_en": clarification_answer,
        }}
        provider_ms = 0.0
        _apr_timing_log("local_clarification_ready", provider_started,
            options=len(pending.get("options") or []), active_topic=topic_name,
            original_request_chars=len(_text(pending.get("original_request"))))
    else:
        world_fast_response = None
        if isinstance(world_navigation_plan, dict):
            try:
                from blocks.C_WORLD_ROOM import build_navigation_response as _build_world_navigation_response
                world_fast_response = await asyncio.to_thread(
                    _build_world_navigation_response,
                    request,
                    plan=world_navigation_plan,
                    language=display_language,
                )
                if isinstance(world_fast_response, dict) and world_fast_response.get("handled"):
                    world_navigation_result = world_fast_response
                    _world_machine = world_fast_response.get("machine_response")
                    if isinstance(_world_machine, dict):
                        _world_metadata = _world_machine.setdefault("metadata", {})
                        if isinstance(_world_metadata, dict):
                            _world_metadata["identity"] = identity
                    provider_packet = {"machine_response": _world_machine if isinstance(_world_machine, dict) else {}}
                    provider_ms = round((time.perf_counter() - provider_started) * 1000, 1)
                    _apr_timing_log(
                        "world_navigation_fast_path", provider_started,
                        provider_calls=0,
                        kind=_text(world_navigation_plan.get("kind")),
                        route_verified=bool(world_fast_response.get("route_data")),
                        map_image=bool(world_fast_response.get("map_image_url")),
                    )
            except Exception as _world_fast_path_error:
                _apr_timing_log("world_navigation_fast_path_unavailable", None, error=type(_world_fast_path_error).__name__)
        wallet_fast_response = None
        if not isinstance(world_navigation_result, dict):
            try:
                from blocks.C_IT_ROOM import build_video_wallet_navigation_response
                wallet_fast_response = build_video_wallet_navigation_response(request)
            except Exception as _wallet_fast_path_error:
                _apr_timing_log(
                    "it_room_video_wallet_fast_path_unavailable", None,
                    error=type(_wallet_fast_path_error).__name__,
                )
        if isinstance(world_navigation_result, dict):
            pass  # provider_packet already contains the deterministic C.World response.
        elif isinstance(wallet_fast_response, dict):
            provider_packet = {"machine_response": wallet_fast_response}
            provider_ms = 0.0
            _apr_timing_log(
                "it_room_video_wallet_fast_path", provider_started,
                provider_calls=0,
                deterministic=True,
                user_key=_apr_diag_ref(uid),
                message_key=_apr_diag_ref(identity.get("message_id")),
            )
        else:
            try:
                provider_packet = await generate_text(request)
            except Exception:
                if image_generation_reserved:
                    release_free_media_reservation(uid, identity["message_id"], "generation")
                raise
            provider_ms = round((time.perf_counter() - provider_started) * 1000, 1)
    provider_machine = provider_packet.get("machine_response") if isinstance(provider_packet, dict) else {}
    provider_machine = provider_machine if isinstance(provider_machine, dict) else {}
    provider_meta_for_log = provider_machine.get("metadata") if isinstance(provider_machine.get("metadata"), dict) else {}
    _apr_timing_log("provider_wait_complete", provider_started,
        request_id_key=_apr_diag_ref(getattr(request, "request_id", "")), provider_ms=provider_ms,
        answer_chars=len(_text(provider_machine.get("answer") or provider_machine.get("content"))),
        render_blocks=len(provider_machine.get("render_blocks") or []), artifacts=len(provider_machine.get("artifacts") or []),
        input_tokens=(provider_meta_for_log.get("usage") or {}).get("input_tokens"),
        output_tokens=(provider_meta_for_log.get("usage") or {}).get("output_tokens"),
        provider_fallback=bool(provider_meta_for_log.get("provider_fallback")),
        local_clarification=bool(provider_meta_for_log.get("local_clarification")))

    raw = provider_packet.get("machine_response") if isinstance(provider_packet, dict) else None
    if not isinstance(raw, dict):
        raise RuntimeError("PROVIDER_CONTRACT_MISSING")

    # IT Room is consulted before OpenAI. It resolves internal routes and verified
    # controls; the final user-facing pass below localizes the answer, removes
    # technical paths, and appends only vetted sanitized gallery references.
    raw_metadata_for_it = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    if bool(request.routing.get("site_help_requested")) and not raw_metadata_for_it.get("deterministic_site_navigation"):
        try:
            from blocks.C_IT_ROOM import ensure_site_navigation_response
            raw = ensure_site_navigation_response(raw, request)
            provider_packet["machine_response"] = raw
            _apr_timing_log(
                "it_room_provider_response_enriched", None,
                provider_handoff=True,
                provider_answer_chars=len(_text(raw.get("answer") or raw.get("content"))),
                render_blocks=len(raw.get("render_blocks") or []),
            )
        except Exception as _it_postprocess_error:
            _apr_timing_log(
                "it_room_postprocess_unavailable", None,
                error=type(_it_postprocess_error).__name__,
                provider_answer_preserved=True,
            )

    provider_metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    asset_summary_started = time.perf_counter()
    _persist_asset_analysis_summaries(
        uid,
        identity,
        attachment_index,
        provider_metadata.get("dialogue_memory_record"),
    )
    _apr_timing_log("asset_summary_persist", asset_summary_started, attachment_index_count=len(attachment_index))

    response_package_started = time.perf_counter()
    answer = _text(raw.get("answer") or raw.get("content"))
    if not answer:
        # A provider may return an empty top-level answer even when it produced an
        # artifact-only response. Keep the request renderable and truthful instead
        # of throwing before the image/diagram packaging path gets a chance to run.
        intent_for_empty_answer = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
        language_for_empty_answer = _text((interpretation.get("input") or {}).get("display_language")).lower()
        if language_for_empty_answer.startswith(("uk", "ua")):
            answer = "Текстова відповідь від моделі порожня. Перевір візуальний результат нижче або повтори запит."
        elif language_for_empty_answer.startswith("en"):
            answer = "The model returned no text. Check the visual result below or retry the request."
        else:
            answer = "Модель вернула пустой текстовый ответ. Проверь визуальный результат ниже или повтори запрос."
        raw["answer"] = answer
        raw["content"] = answer
        raw["summary"] = _text(raw.get("summary")) or answer[:180]

    # The existing TextModule participates only as the canonical response
    # packaging/sanitization layer; it never creates a second Provider call.
    raw_blocks = [dict(x) for x in (raw.get("render_blocks") or []) if isinstance(x, dict)]
    raw_artifacts = [dict(x) for x in (raw.get("artifacts") or []) if isinstance(x, dict)]
    _april_ui_reference_gallery = None
    _april_ui_help_active = bool(
        request.routing.get("site_help_requested")
        or (interpretation.get("intent") or {}).get("site_navigation_help")
        or (interpretation.get("request_structure") or {}).get("site_navigation_help")
    )
    if _april_ui_help_active:
        try:
            from blocks.C_IT_ROOM import (
                build_april_ui_reference_gallery as _build_april_ui_reference_gallery,
                sanitize_april_ui_user_payload as _sanitize_april_ui_user_payload,
                sanitize_april_ui_user_text as _sanitize_april_ui_user_text,
                _site_full_interface_overview_requested as _site_full_interface_overview_requested,
            )
            _ui_language = str(display_language or "ru")
            # Internal page routes are lookup keys only. Translate the answer and
            # every visible text block into the viewer's language before packaging.
            answer = _sanitize_april_ui_user_text(answer, _ui_language)
            raw["answer"] = answer
            raw["content"] = _sanitize_april_ui_user_text(raw.get("content") or answer, _ui_language)
            raw["summary"] = _sanitize_april_ui_user_text(raw.get("summary") or answer[:180], _ui_language)
            raw_blocks = _sanitize_april_ui_user_payload(raw_blocks, _ui_language)
            raw_artifacts = _sanitize_april_ui_user_payload(raw_artifacts, _ui_language)
            _gallery_query = str(request.conversation.get("current_request") or current_text or "")
            _gallery_request = {
                "query": _gallery_query,
                "authenticated_plan": _authenticated_ui_plan,
                "constraints": {"display_language": _ui_language, "authenticated_plan": _authenticated_ui_plan},
                "intent": request.intent,
                "routing": {**dict(request.routing), "authenticated_plan": _authenticated_ui_plan},
            }
            _gallery_limit = 4 if _site_full_interface_overview_requested(_gallery_query) else 2
            _april_ui_reference_gallery = _build_april_ui_reference_gallery(
                _gallery_request, max_images=_gallery_limit
            )
        except Exception as _april_ui_delivery_error:
            _apr_timing_log(
                "free_it_room_reference_gallery_unavailable", None,
                error=type(_april_ui_delivery_error).__name__,
            )
    intent_policy = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
    image_edit_restricted = bool(intent_policy.get("image_edit_restricted")) and not free_image_edit_reserved
    if image_edit_restricted:
        # The local policy response was selected before Provider. Keep this
        # second guard so a malformed future packet cannot leak a replacement
        # image or image artifact through the SceneContract.
        notice = _localized_free_image_edit_notice(restriction_language)
        answer = notice
        raw["answer"] = notice
        raw["content"] = notice
        raw["summary"] = notice
        text_renderer = get_web_renderer_registration("text")
        raw_blocks = [{
            "type": "text",
            "renderer": text_renderer.get("renderer", "MessageTextBlock"),
            "viewer": text_renderer.get("viewer", "MessageTextBlock"),
            "content": notice,
        }]
        raw_artifacts = []
        intent_policy["wants_image"] = False
        intent_policy["explicit_generation_request"] = False

    wants_image = bool(intent_policy.get("wants_image")) and not image_edit_restricted
    if not wants_image:
        raw_blocks = [
            block for block in raw_blocks
            if str(block.get("type") or "").lower() not in {"image", "gallery"}
        ]
        raw_artifacts = [
            artifact for artifact in raw_artifacts
            if str(artifact.get("type") or artifact.get("artifact_type") or "").lower() not in {"image", "generated_image"}
        ]
    else:
        # Image specs remain available in raw provider data for the generator,
        # but a prompt-only block is not a Web image and must not become one.
        raw_blocks = [
            block for block in raw_blocks
            if str(block.get("type") or block.get("artifact_type") or "").lower() not in {"image", "gallery"}
            or _has_concrete_image_source(block)
        ]
        raw_artifacts = [
            artifact for artifact in raw_artifacts
            if str(artifact.get("type") or artifact.get("artifact_type") or "").lower()
                not in {"image", "generated_image", "image_artifact", "image_data", "gallery"}
            or _has_concrete_image_source(artifact)
        ]

    packaged = package_provider_response(
        answer=answer,
        content=_text(raw.get("content") or answer),
        summary=_text(raw.get("summary") or answer[:180]),
        render_blocks=raw_blocks,
        artifacts=raw_artifacts,
    )
    _apr_timing_log("response_package_ready", response_package_started, answer_chars=len(answer),
        raw_render_blocks=len(raw_blocks), raw_artifacts=len(raw_artifacts),
        packaged_blocks=len(packaged.get("render_blocks") or []), packaged_artifacts=len(packaged.get("artifacts") or []))

    # C.World already places its provider-backed GalleryBlock in the machine
    # response. Google serves the image directly to the client; this server does
    # not download, duplicate, or persist a copy of the map.
    image_result = None
    if (interpretation.get("intent") or {}).get("wants_image"):
        image_started = time.perf_counter()
        if free_image_edit_reserved:
            try:
                image_result = await _edit_free_image_artifact(interpretation, visual_context or [])
                if image_result:
                    commit_free_media_reservation(uid, identity["message_id"], "image_edit")
                    _apr_timing_log(
                        "free_image_edit_bonus_committed", None,
                        user_key=_apr_diag_ref(uid), message_key=_apr_diag_ref(identity.get("message_id")),
                    )
                else:
                    release_free_media_reservation(uid, identity["message_id"], "image_edit")
            except Exception as edit_error:
                release_free_media_reservation(uid, identity["message_id"], "image_edit")
                image_result = None
                _apr_timing_log(
                    "free_image_edit_failed", image_started,
                    error_type=type(edit_error).__name__,
                    user_key=_apr_diag_ref(uid), message_key=_apr_diag_ref(identity.get("message_id")),
                )
            language_key = _text(restriction_language).lower().replace("_", "-").split("-", 1)[0]
            if language_key == "uk":
                language_key = "ua"
            edit_status = "success" if image_result else "failed"
            edit_messages = {
                "ru": {
                    "success": "Готово — внесла запрошенное изменение в исходное изображение. Ниже результат.",
                    "failed": "Не удалось изменить изображение. Исходник сохранён, бонусная операция возвращена — попробуй ещё раз.",
                },
                "ua": {
                    "success": "Готово — внесла запитану зміну у вихідне зображення. Нижче результат.",
                    "failed": "Не вдалося змінити зображення. Оригінал збережено, бонусну операцію повернуто — спробуй ще раз.",
                },
                "en": {
                    "success": "Done — I applied the requested change to the source image. The result is below.",
                    "failed": "The image could not be edited. Your original is unchanged and the bonus operation has been returned. Please try again.",
                },
                "es": {
                    "success": "Listo: apliqué el cambio solicitado a la imagen original. El resultado está abajo.",
                    "failed": "No se pudo editar la imagen. El original no cambió y se devolvió la operación de bonificación. Inténtalo de nuevo.",
                },
                "de": {
                    "success": "Fertig — ich habe die gewünschte Änderung am Originalbild vorgenommen. Das Ergebnis folgt.",
                    "failed": "Das Bild konnte nicht bearbeitet werden. Das Original ist unverändert und die Bonusaktion wurde zurückerstattet. Bitte versuche es erneut.",
                },
                "fr": {
                    "success": "Terminé — j’ai appliqué la modification demandée à l’image d’origine. Voici le résultat.",
                    "failed": "L’image n’a pas pu être modifiée. L’original est intact et l’opération bonus a été restituée. Réessayez.",
                },
                "it": {
                    "success": "Fatto — ho applicato la modifica richiesta all’immagine originale. Ecco il risultato.",
                    "failed": "Non è stato possibile modificare l’immagine. L’originale è invariato e l’operazione bonus è stata restituita. Riprova.",
                },
                "pl": {
                    "success": "Gotowe — wprowadziłam żądaną zmianę w obrazie źródłowym. Wynik znajduje się poniżej.",
                    "failed": "Nie udało się edytować obrazu. Oryginał pozostał bez zmian, a operacja bonusowa została zwrócona. Spróbuj ponownie.",
                },
                "pt": {
                    "success": "Feito — apliquei a alteração pedida à imagem original. O resultado está abaixo.",
                    "failed": "Não foi possível editar a imagem. O original não foi alterado e a operação bónus foi devolvida. Tenta novamente.",
                },
                "nl": {
                    "success": "Klaar — ik heb de gevraagde wijziging op de originele afbeelding toegepast. Het resultaat staat hieronder.",
                    "failed": "De afbeelding kon niet worden bewerkt. Het origineel is ongewijzigd en de bonusactie is teruggegeven. Probeer het opnieuw.",
                },
            }
            edit_message = edit_messages.get(language_key, edit_messages["ru"])[edit_status]
            packaged["answer"] = edit_message
            packaged["content"] = edit_message
            packaged["summary"] = edit_message
            packaged["render_blocks"] = [{
                "type": "text",
                "renderer": get_web_renderer_registration("text").get("renderer", "MessageTextBlock"),
                "viewer": get_web_renderer_registration("text").get("viewer", "MessageTextBlock"),
                "content": edit_message,
            }]
            _apr_timing_log(
                "free_image_edit", image_started, succeeded=bool(image_result),
                user_key=_apr_diag_ref(uid), message_key=_apr_diag_ref(identity.get("message_id")),
            )
        elif not free_media_limit_reached:
            # New-image generation remains on the existing Free/Premium path.
            try:
                image_result = await _generate_image_artifact(
                    interpretation,
                    raw,
                    identity,
                )
                if image_generation_reserved:
                    if image_result:
                        commit_free_media_reservation(uid, identity["message_id"], "generation")
                    else:
                        release_free_media_reservation(uid, identity["message_id"], "generation")
            except Exception:
                if image_generation_reserved:
                    release_free_media_reservation(uid, identity["message_id"], "generation")
                raise
            _apr_timing_log(
                "image_generation", image_started, succeeded=bool(image_result),
                free_media_limit_reached=False,
            )
        else:
            _apr_timing_log(
                "image_generation_skipped", None,
                reason="free_media_limit_reached_before_provider",
                user_key=_apr_diag_ref(uid),
                message_key=_apr_diag_ref(identity.get("message_id")),
            )
        if image_result:
            image_artifact = image_result.get("artifact") if isinstance(image_result.get("artifact"), dict) else image_result
            packaged["artifacts"].append(image_artifact)
            if _text(image_result.get("room_source")) == "C_WORLD_ROOM":
                # C.World already returns a compact, verified GalleryBlock payload.
                # Do not repeat its base64 image inside artifact/images aliases.
                gallery_payload = image_result.get("gallery_payload") if isinstance(image_result.get("gallery_payload"), dict) else {}
                if gallery_payload.get("images"):
                    packaged["render_blocks"].append({
                        "type": "image",
                        "renderer": get_web_renderer_registration("image").get("renderer", "GalleryBlock"),
                        "viewer": get_web_renderer_registration("image").get("viewer", "GalleryBlock"),
                        "content": "",
                        "payload": gallery_payload,
                    })
            else:
                # Preserve the established compatibility-rich payload for all
                # existing image-generation and image-editing paths.
                artifact_payload = image_artifact.get("payload") if isinstance(image_artifact.get("payload"), dict) else {}
                image_items = image_artifact.get("images") if isinstance(image_artifact.get("images"), list) else artifact_payload.get("images", [])
                image_items = image_items if isinstance(image_items, list) else []
                visible_image_payload = dict(artifact_payload)
                if image_items:
                    visible_image_payload["images"] = image_items
                for key in ("src", "url", "image", "image_data_uri", "image_base64", "title", "alt", "caption", "width", "height", "mime_type"):
                    if key not in visible_image_payload and image_artifact.get(key) not in (None, "", [], {}):
                        visible_image_payload[key] = image_artifact[key]
                image_block = {
                    "type": "image",
                    "renderer": get_web_renderer_registration("image").get("renderer", "GalleryBlock"),
                    "viewer": get_web_renderer_registration("image").get("viewer", "GalleryBlock"),
                    "content": "",
                    "payload": visible_image_payload,
                    "artifact": image_artifact,
                    "images": image_items,
                }
                packaged["render_blocks"].append(image_block)


    # Free users can purchase C_VIDEO credits without upgrading their dialogue
    # plan. Execute the same room after Interpretation, package the real MP4 into
    # the shared VideoBlock, and persist its exact bytes with this 12-hour pair.
    video_result: dict[str, Any] | None = None
    video_generation_error = ""
    _video_intent = interpretation.get("intent") if isinstance(interpretation, dict) and isinstance(interpretation.get("intent"), dict) else {}
    _video_outputs = _video_intent.get("requested_outputs") if isinstance(_video_intent.get("requested_outputs"), list) else []
    _video_generation_authorized = bool(
        _text(video_plan.get("action")).lower() in {"generate", "edit"}
        and _video_intent.get("wants_video") is True
        and "video" in {_text(value).lower() for value in _video_outputs if _text(value)}
        and _video_intent.get("video_generation_authorized") is True
        and _video_intent.get("video_execution_owner") == "C_VIDEO"
    )
    if _text(video_plan.get("action")).lower() in {"generate", "edit"} and not _video_generation_authorized:
        video_plan.update({"action": "none", "requires_video_provider": False, "requires_ffmpeg": False, "artifact_type": "text"})
        _apr_timing_log("c_video_operation_blocked", None, plan="free", reason="interpretation_did_not_authorize_video")
    if _video_generation_authorized:
        video_started = time.perf_counter()
        try:
            video_result = await _execute_c_video_operation(
                video_plan, original or current_text, attachments or [], visual_context or [],
                source_language=_text((translation or {}).get("source_language") or display_language or ""),
                timeout_seconds=int(os.getenv("APRIL_VIDEO_TASK_TIMEOUT_SECONDS", "420") or 420),
                user_id=uid,
                operation_ref=_text(identity.get("message_id") or identity.get("flow_id")),
            )
        except Exception as video_error:
            video_generation_error = _text(video_error)[:600]
            video_result = None
            _apr_timing_log(
                "c_video_operation_failed", video_started,
                plan="free", action=_text(video_plan.get("action") or "generate"), error_type=type(video_error).__name__,
                error=video_generation_error[:200],
            )

        video_bytes = video_result.get("video_bytes") if isinstance(video_result, dict) else None
        if isinstance(video_bytes, (bytes, bytearray)) and video_bytes and len(video_bytes) <= _MAX_VIDEO_BYTES:
            language_key = _text(display_language).lower().replace("_", "-").split("-", 1)[0]
            _duration = int(float(video_result.get("duration_seconds") or 3))
            _duration_limit = int(video_result.get("duration_limit_seconds") or 60)
            _video_operation = _text(video_result.get("operation") or video_plan.get("action") or "generate").lower()
            if _video_operation == "edit":
                video_success_copy = {
                    "ru": "Готово: исходное видео изменено по вашему запросу. MP4 сохранён в артефактах этого диалога.",
                    "uk": "Готово: вихідне відео змінено за вашим запитом. MP4 збережено в артефактах цього діалогу.",
                    "en": "Done: the source video was edited as requested. The MP4 is saved in this conversation's artifacts.",
                }
            elif video_result.get("duration_was_default") is True:
                video_success_copy = {
                    "ru": f"Готово: видео длительностью {_duration} с. Вы не указали время, поэтому я создала короткий ролик на 3 с по умолчанию. Для следующего видео укажите длительность прямо в запросе, например: «создай видео на 15 секунд». Максимум для текущих настроек — {_duration_limit} с.",
                    "uk": f"Готово: відео тривалістю {_duration} с. Ви не вказали час, тому я створила короткий ролик на 3 с за замовчуванням. Для наступного відео вкажіть тривалість у запиті, наприклад: «створи відео на 15 секунд». Максимум для поточних налаштувань — {_duration_limit} с.",
                    "en": f"Done: your short video is {_duration} seconds long. No duration was specified, so I used the {_duration}-second default. For a longer clip, include the length in your request, for example: ‘create a 15-second video’. The maximum for the current settings is {_duration_limit} seconds.",
                }
            else:
                video_success_copy = {
                    "ru": f"Видео создано. Длительность — {_duration} с. MP4 сохранён в артефактах этого диалога.",
                    "uk": f"Відео створено. Тривалість — {_duration} с. MP4 збережено в артефактах цього діалогу.",
                    "en": f"Video created — {_duration} seconds. The MP4 is saved in this conversation's artifacts.",
                }
            _success_status = (
                "edit_success" if _video_operation == "edit"
                else "default_success" if video_result.get("duration_was_default") is True
                else "success"
            )
            video_answer = (
                _localized_video_status(language_key, _success_status, duration=_duration, limit=_duration_limit)
                or video_success_copy.get(language_key, video_success_copy["en"])
            )
            generated_video_bytes = bytes(video_bytes)
            generated_video_name = _text(video_result.get("filename") or f"april-video-{identity['message_id'][-10:]}.mp4")[:240]
            generated_video_hash = hashlib.sha256(generated_video_bytes).hexdigest()
            video_asset_pointer = {
                "message_id": identity["message_id"],
                "sha256": generated_video_hash,
                "filename": generated_video_name,
                "mime_type": "video/mp4",
                "size_bytes": len(generated_video_bytes),
                "output_type": "video",
            }
            video_payload = {
                "filename": generated_video_name,
                "mime_type": "video/mp4",
                "size_bytes": len(generated_video_bytes),
                # SceneContract accepts a video renderer only when its source is
                # already bound to a verifiable message+SHA asset reference.
                # The same pointer is revalidated against the persisted DB row below.
                "asset_ref": dict(video_asset_pointer),
                "description": _text(original or current_text)[:600],
                "provider": _text(video_result.get("provider")),
                "model": _text(video_result.get("model")),
                "prompt_language": _text(video_result.get("prompt_language")),
                "prompt_translation_warning": _text(video_result.get("prompt_translation_warning"))[:240],
                "duration_seconds": video_result.get("duration_seconds"),
                "duration_was_default": bool(video_result.get("duration_was_default")),
                "requested_duration_seconds": video_result.get("requested_duration_seconds"),
                "duration_limit_seconds": video_result.get("duration_limit_seconds"),
                "fps": video_result.get("fps"),
                "resolution": _text(video_result.get("resolution")),
                "ratio": _text(video_result.get("ratio")),
                "audio": bool(video_result.get("audio")),
                "task_id": _text(video_result.get("task_id")),
                "operation": _video_operation,
                "billing": video_result.get("billing") if isinstance(video_result.get("billing"), dict) else {},
            }
            try:
                video_block = _build_c_video_render_block(video_payload)
                packaged["render_blocks"] = [
                    block for block in (packaged.get("render_blocks") or [])
                    if not isinstance(block, dict) or _text(block.get("type") or block.get("artifact_type")).lower() != "video"
                ]
                packaged["render_blocks"].append(video_block)
                packaged.setdefault("artifacts", []).append({
                    "type": "video", "artifact_type": "video",
                    "filename": video_payload["filename"], "mime_type": "video/mp4",
                    "provider": video_payload["provider"], "model": video_payload["model"],
                    "duration_seconds": video_payload["duration_seconds"],
                    "operation": _video_operation, "source_room": "C_VIDEO",
                })
                packaged["answer"] = video_answer
                packaged["content"] = video_answer
                packaged["summary"] = video_answer
                answer = video_answer
                raw["answer"] = video_answer
                raw["content"] = video_answer
                raw["summary"] = video_answer
                raw["internal_answer_en"] = "C_VIDEO generated a valid MP4; it will be persisted as a Free dialogue asset."
                _apr_timing_log(
                    "c_video_operation_complete", video_started,
                    plan="free", action=_video_operation, video_bytes=len(video_bytes),
                    renderer="VideoBlock", room="C_VIDEO",
                )
            except Exception as render_error:
                video_generation_error = f"VIDEO_RENDER_CONTRACT_FAILED: {type(render_error).__name__}: {render_error}"[:600]
                video_result = None
        elif video_result is not None:
            video_generation_error = "C_VIDEO returned no valid MP4 bytes or the file exceeds the 25 MiB limit."
            video_result = None

        if video_result is None:
            language_key = _text(display_language).lower().replace("_", "-").split("-", 1)[0]
            localized = {
                "VIDEO_WALLET_NOT_ENABLED": {
                    "ru": "Сначала подключите отдельный видеобаланс в личном кабинете. Для этого не требуется Premium.",
                    "uk": "Спочатку підключіть окремий відеобаланс в особистому кабінеті. Premium для цього не потрібен.",
                    "en": "Connect the separate Video Wallet in your profile first. Premium is not required.",
                },
                "VIDEO_WALLET_INSUFFICIENT_FUNDS": {
                    "ru": "На отдельном видеобалансе недостаточно средств. Пополните его и повторите запрос; Premium покупать не нужно.",
                    "uk": "На окремому відеобалансі недостатньо коштів. Поповніть його та повторіть запит; Premium купувати не потрібно.",
                    "en": "The separate Video Wallet balance is too low. Top it up and retry; you do not need Premium.",
                },
                "MAGIC_HOUR_COMMERCIAL_RIGHTS_NOT_CONFIRMED": {
                    "ru": "Генерация временно недоступна: на сервере не подтверждены коммерческие права видеопровайдера.",
                    "uk": "Генерація тимчасово недоступна: на сервері не підтверджено комерційні права відеопровайдера.",
                    "en": "Video generation is temporarily unavailable because the provider's commercial-use rights are not confirmed on the server.",
                },
                "MAGIC_HOUR_API_KEY_NOT_CONFIGURED": {
                    "ru": "На сервере не настроен ключ видеопровайдера. Пополнение видеобаланса сейчас не поможет — сначала нужно настроить провайдера.",
                    "uk": "На сервері не налаштовано ключ відеопровайдера. Поповнення відеобалансу зараз не допоможе — спочатку потрібно налаштувати провайдера.",
                    "en": "The video provider API key is not configured. A top-up will not help until the provider is configured.",
                },
                "APRIL_MAGIC_HOUR_COST_NOT_CONFIGURED": {
                    "ru": "На сервере не настроена стоимость кредитов видеопровайдера. Генерация остановлена без неверного списания.",
                    "uk": "На сервері не налаштовано вартість кредитів відеопровайдера. Генерацію зупинено без неправильного списання.",
                    "en": "The video provider credit cost is not configured. Generation was stopped to prevent an incorrect charge.",
                },
                "VIDEO_WALLET_AUTH_REQUIRED": {
                    "ru": "Для покупки и списания видеокредитов требуется авторизованный аккаунт April.",
                    "uk": "Для купівлі та списання відеокредитів потрібен авторизований акаунт April.",
                    "en": "An authenticated April account is required to purchase and spend video credits.",
                },
            }
            error_upper = video_generation_error.upper()
            matched = next((key for key in localized if key in error_upper), "")
            if matched:
                _status_by_error = {
                    "VIDEO_WALLET_NOT_ENABLED": "wallet_not_enabled",
                    "VIDEO_WALLET_INSUFFICIENT_FUNDS": "wallet_insufficient",
                    "MAGIC_HOUR_COMMERCIAL_RIGHTS_NOT_CONFIRMED": "rights_not_confirmed",
                    "MAGIC_HOUR_API_KEY_NOT_CONFIGURED": "api_key_missing",
                    "APRIL_MAGIC_HOUR_COST_NOT_CONFIGURED": "cost_not_configured",
                    "VIDEO_WALLET_AUTH_REQUIRED": "wallet_auth_required",
                }
                video_answer = (
                    _localized_video_status(language_key, _status_by_error.get(matched, ""))
                    or localized[matched].get(language_key, localized[matched]["en"])
                )
            elif "VIDEO_DURATION_EXPRESSION_UNSUPPORTED" in error_upper:
                video_answer = _localized_video_status(language_key, "duration_unsupported") or {
                    "ru": "Я не смогла однозначно распознать указанную длительность. Напишите её числом и единицей, например: «15 секунд» или «1 минута». Видео не запускалось и видеобаланс не списывался.",
                    "uk": "Я не змогла однозначно розпізнати вказану тривалість. Напишіть її числом і одиницею, наприклад: «15 секунд» або «1 хвилина». Відео не запускалося, відеобаланс не списувався.",
                    "en": "I could not reliably parse that duration. Please write a number and unit, such as ‘15 seconds’ or ‘1 minute’. No video job was submitted and no Video Wallet balance was charged.",
                }.get(language_key, "Please state the duration as a number plus unit, such as 15 seconds. No video was submitted.")
            elif "VIDEO_DURATION_LIMIT_EXCEEDED" in error_upper:
                _limit_match = re.search(r"max=(\d+)", error_upper)
                _limit = int(_limit_match.group(1)) if _limit_match else 60
                video_answer = _localized_video_status(language_key, "duration_limit", limit=_limit) or {
                    "ru": f"Запрошенная длительность превышает лимит текущих настроек. Максимум для одного ролика сейчас — {_limit} с. Укажите длительность до {_limit} с; запрос не был отправлен провайдеру.",
                    "uk": f"Запитана тривалість перевищує ліміт поточних налаштувань. Максимум для одного ролика зараз — {_limit} с. Вкажіть тривалість до {_limit} с; запит не надсилався провайдеру.",
                    "en": f"The requested duration exceeds the current settings. One clip can be up to {_limit} seconds. Choose a duration of {_limit} seconds or less; the request was not sent to the provider.",
                }.get(language_key, f"The current maximum is {_limit} seconds; the request was not sent to the provider.")
            elif "MAGIC_HOUR_HTTP_402" in error_upper:
                video_answer = _localized_video_status(language_key, "provider_rejected") or {
                    "ru": "Видеопровайдер отклонил задачу из-за ограничения тарифа или параметров. Неуспешная генерация не должна списывать пользовательский видеобаланс.",
                    "uk": "Відеопровайдер відхилив завдання через обмеження тарифу або параметрів. Невдала генерація не повинна списувати користувацький відеобаланс.",
                    "en": "The video provider rejected this job because of a plan or parameter restriction. A failed generation should not consume the user's video balance.",
                }.get(language_key, "The video provider rejected this job because of a plan or parameter restriction.")
            else:
                video_answer = _localized_video_status(language_key, "generic_failure") or {
                    "ru": "Не удалось создать MP4. Карточка видео не будет показана без готового файла. Проверьте видеопровайдера и видеобаланс, затем повторите запрос.",
                    "uk": "Не вдалося створити MP4. Картка відео не відображатиметься без готового файлу. Перевірте відеопровайдера та відеобаланс і повторіть запит.",
                    "en": "The MP4 could not be generated. April will not show a video card without a real file. Check the provider and Video Wallet, then retry.",
                }.get(language_key, "The MP4 could not be generated. Check the provider and Video Wallet, then retry.")
            packaged["render_blocks"] = [
                block for block in (packaged.get("render_blocks") or [])
                if not isinstance(block, dict) or _text(block.get("type") or block.get("artifact_type")).lower() != "video"
            ]
            packaged["artifacts"] = [
                item for item in (packaged.get("artifacts") or [])
                if not isinstance(item, dict) or _text(item.get("type") or item.get("artifact_type")).lower() != "video"
            ]
            packaged["answer"] = video_answer
            packaged["content"] = video_answer
            packaged["summary"] = video_answer[:180]
            answer = video_answer
            raw["answer"] = video_answer
            raw["content"] = video_answer
            raw["summary"] = video_answer[:180]
            raw["render_blocks"] = list(packaged["render_blocks"])
            raw["artifacts"] = list(packaged["artifacts"])
            raw["internal_answer_en"] = "C_VIDEO did not return a persistable MP4 artifact."
            _apr_timing_log(
                "c_video_operation_failed_final", video_started,
                plan="free", action=_text(video_plan.get("action") or "generate"), error=video_generation_error[:200],
            )

    normalized_blocks = list(packaged["render_blocks"] or [])
    if not normalized_blocks:
        normalized_blocks = [
            {
                "type": "text",
                "renderer": get_web_renderer_registration("text").get("renderer", "MessageTextBlock"),
                "viewer": get_web_renderer_registration("text").get("viewer", "MessageTextBlock"),
                "content": packaged["answer"],
            }
        ]
    if isinstance(_april_ui_reference_gallery, dict):
        _existing_gallery_sources = {
            str((block.get("payload") or {}).get("source_kind") or "")
            for block in normalized_blocks
            if isinstance(block, dict) and isinstance(block.get("payload"), dict)
        }
        if "sanitized_april_ui_reference" not in _existing_gallery_sources:
            normalized_blocks.append(_april_ui_reference_gallery)
            _apr_timing_log(
                "free_it_room_reference_gallery_attached", None,
                image_count=len((_april_ui_reference_gallery.get("payload") or {}).get("images") or []),
                renderer="GalleryBlock",
                source="allow_listed_sanitized_it_room_capture",
                image_generation_called=False,
                live_screen_claim=False,
                plan=_authenticated_ui_plan,
            )

    response = MachineResponse(
        answer=packaged["answer"],
        content=packaged["content"],
        summary=packaged["summary"],
        render_blocks=normalized_blocks,
        artifacts=list(packaged["artifacts"]),
        metadata={
            "provider_ms": provider_ms,
            "identity": identity,
            "interpretation": interpretation,
            "selected_rooms": selected_rooms,
            "render_plan": render_plan,
            "image_generated": bool(image_result),
            "local_clarification": bool(provider_metadata.get("local_clarification")),
            "local_policy_response": bool(provider_metadata.get("local_policy_response")),
            "dialogue_memory_record": (
                raw.get("metadata", {}).get("dialogue_memory_record", {})
                if isinstance(raw.get("metadata"), dict) else {}
            ),
            "provider_fallback": bool(provider_metadata.get("provider_fallback")),
            "provider_error_code": _text(provider_metadata.get("provider_error_code")),
        },
    )

    # Provider responses do not get to change the authenticated identity.
    if _april_ui_help_active:
        # MachineResponse is now the canonical user-facing copy; preserve the same
        # sanitized text in the raw response aliases used by persistence.
        raw["answer"] = response.answer
        raw["content"] = response.content
        raw["summary"] = response.summary
        raw["render_blocks"] = list(response.render_blocks or [])
        raw["artifacts"] = list(response.artifacts or [])

    response_identity = {
        **identity,
        **dict(response.metadata.get("identity") or {}),
    }
    assert_identity_match(identity, response_identity)

    rows_for_turn = dialogue_context.get("candidates") or []
    turn_index = (
        max(
            [int(item.get("turn_index") or 0) for item in rows_for_turn],
            default=-1,
        )
        + 1
    )
    if _text(dialogue_context.get("relation")).upper() == "NEW":
        turn_index = 0

    scene_started = time.perf_counter()
    result = _build_scene(
        response,
        identity,
        interpretation,
        turn_index,
        {
            "canonical_route": CANONICAL_ROUTE,
            "processor_version": PROCESSOR_VERSION,
            "plan": "free",
            "stages": [
                "bot.ru",
                "input_reader",
                "state_manager_search",
                "interpretation_identity",
                "C_ARTIFACT_CONTRACT",
                "provider_luna",
                "C_APRIL_IMAGES_GENERATOR" if image_result else "",
                "SceneContract",
                "RenderMessage",
                "bot.ru",
                "Web",
            ],
        },
    )
    _apr_timing_log("scene_contract_build", scene_started,
        render_blocks=len(response.render_blocks or []), answer_chars=len(response.answer or ""))

    # Persist the complete structured turn after Provider/SceneContract.
    # PostgreSQL remains storage only; State Manager will search these fields
    # on the next request.
    safe_visual_context = dict(request.visual_context)
    safe_visual_items: list[dict[str, Any]] = []
    for item in (request.visual_context.get("items") or []) if isinstance(request.visual_context, dict) else []:
        if not isinstance(item, dict):
            continue
        safe_visual_items.append({
            "type": _text(item.get("type") or "input_image"),
            "filename": _text(item.get("filename") or "image"),
            "source_type": _text(item.get("source_type") or "image"),
            "mime_type": _text(item.get("mime_type") or "image/*"),
            "asset_role": _text(item.get("asset_role") or "user_input"),
            "asset_message_id": _text(item.get("asset_message_id") or identity["message_id"]),
            "output_type": _text(item.get("output_type")),
            "internal_reference_only": bool(item.get("internal_reference_only")),
            "private_reference_asset_id": _text(item.get("private_reference_asset_id")) if item.get("internal_reference_only") else "",
        })
    safe_visual_context["items"] = safe_visual_items
    safe_visual_context["has_input_images"] = any(
        not item.get("internal_reference_only") and item.get("asset_role") != "internal_reference"
        for item in safe_visual_items
    )
    safe_visual_context["has_private_ui_reference_images"] = any(
        item.get("internal_reference_only") for item in safe_visual_items
    )

    output_asset_persist_started = time.perf_counter()
    generated_asset_saved = False
    output_asset_refs: list[dict[str, Any]] = []
    durable_asset_payloads: list[dict[str, Any]] = []
    for input_asset in persistable_input_assets[:6]:
        encoded = _text(input_asset.get("content_base64"))
        if not encoded:
            continue
        try:
            input_bytes = base64.b64decode(encoded, validate=True)
        except Exception:
            continue
        if not input_bytes or len(input_bytes) > 8 * 1024 * 1024:
            continue
        input_kind = _text(input_asset.get("kind")).lower()
        if input_kind not in {"image", "file", "text_file"}:
            continue
        input_mime = _text(input_asset.get("mime_type") or input_asset.get("content_type") or "application/octet-stream")
        source_filename = _text(input_asset.get("filename") or "user-attachment")[:240]
        source_analysis = next((
            _text(index_item.get("analysis_summary") or index_item.get("summary"))[:1200]
            for index_item in attachment_index
            if isinstance(index_item, dict)
            and _text(index_item.get("filename")) == source_filename
            and _text(index_item.get("kind")).lower() == input_kind
        ), "")
        durable_asset_payloads.append({
            "kind": input_kind,
            "mime_type": input_mime,
            "asset_role": "user_input",
            "output_type": "input",
            "filename": source_filename,
            "message_id": identity["message_id"],
            "size_bytes": len(input_bytes),
            "sha256": hashlib.sha256(input_bytes).hexdigest(),
            "source_type": _text(input_asset.get("source_type") or input_kind),
            "analysis_summary": source_analysis,
            "content_base64": encoded,
        })

    if image_result:
        # The generator returns validated raw bytes as well as a scene artifact.
        # Persist raw bytes first; artifact fields are the compatibility fallback.
        direct_image_bytes = image_result.get("image_bytes")
        direct_mime = _text(image_result.get("mime_type") or "image/png")
        if isinstance(direct_image_bytes, (bytes, bytearray)) and direct_image_bytes:
            generated_image = (bytes(direct_image_bytes), direct_mime)
        else:
            generated_image = _image_payload_bytes(image_result.get("artifact") or image_result)
        if generated_image:
            generated_bytes, generated_mime = generated_image
            # Free keeps image bytes in the existing per-turn dialogue_memory JSONB
            # for its normal 12-hour retention window. There is no sidecar table and
            # no global asset scan; restore reads only the selected message IDs.
            if len(generated_bytes) <= 8 * 1024 * 1024:
                image_hash = hashlib.sha256(generated_bytes).hexdigest()
                image_artifact = image_result.get("artifact") if isinstance(image_result.get("artifact"), dict) else {}
                prompt_text = _text(
                    image_result.get("prompt")
                    or image_result.get("openai_structured_visual_plan_semantic")
                    or image_artifact.get("prompt")
                    or image_artifact.get("openai_structured_visual_plan_semantic")
                )[:1200]
                width = int(image_result.get("width") or 0)
                height = int(image_result.get("height") or 0)
                if len(generated_bytes) >= 24 and generated_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                    import struct as _struct
                    width = width or int(_struct.unpack(">I", generated_bytes[16:20])[0])
                    height = height or int(_struct.unpack(">I", generated_bytes[20:24])[0])
                durable_asset_payloads.append({
                    "kind": "image", "mime_type": generated_mime or "image/png",
                    "asset_role": "april_output", "output_type": "image",
                    "filename": f"april-generated-{identity['message_id'][-10:]}.png",
                    "message_id": identity["message_id"], "size_bytes": len(generated_bytes),
                    "sha256": image_hash, "width": width, "height": height,
                    "prompt": prompt_text, "analysis_summary": prompt_text,
                    "source_type": "april_generated",
                    "content_base64": base64.b64encode(generated_bytes).decode("ascii"),
                })
                output_asset_refs.append({
                    "filename": f"april-generated-{identity['message_id'][-10:]}.png",
                    "kind": "image", "mime_type": generated_mime or "image/png",
                    "asset_role": "april_output", "output_type": "image",
                    "message_id": identity["message_id"], "size_bytes": len(generated_bytes),
                    "sha256": image_hash, "width": width, "height": height,
                })
                generated_asset_saved = True


    video_asset_ref: dict[str, Any] | None = None
    if isinstance(video_result, dict):
        generated_video_bytes = video_result.get("video_bytes")
        generated_video_bytes = bytes(generated_video_bytes) if isinstance(generated_video_bytes, (bytes, bytearray)) else b""
        if generated_video_bytes and len(generated_video_bytes) <= _MAX_VIDEO_BYTES:
            generated_video_name = _text(video_result.get("filename") or f"april-video-{identity['message_id'][-10:]}.mp4")[:240]
            generated_video_hash = hashlib.sha256(generated_video_bytes).hexdigest()
            video_asset_ref = {
                "filename": generated_video_name,
                "kind": "video",
                "mime_type": "video/mp4",
                "asset_role": "april_output",
                "output_type": "video",
                "message_id": identity["message_id"],
                "size_bytes": len(generated_video_bytes),
                "sha256": generated_video_hash,
            }
            durable_asset_payloads.append({
                "kind": "video", "mime_type": "video/mp4", "asset_role": "april_output",
                "output_type": "video", "filename": generated_video_name,
                "message_id": identity["message_id"], "size_bytes": len(generated_video_bytes),
                "sha256": generated_video_hash,
                "content_base64": base64.b64encode(generated_video_bytes).decode("ascii"),
                "source_type": "free_c_video", "operation": _text(video_result.get("operation") or video_plan.get("action") or "generate"),
                "provider": _text(video_result.get("provider")),
                "model": _text(video_result.get("model")),
                "prompt_language": _text(video_result.get("prompt_language")),
                "duration_seconds": video_result.get("duration_seconds"),
                "fps": video_result.get("fps"),
                "resolution": _text(video_result.get("resolution")),
                "ratio": _text(video_result.get("ratio")),
                "task_id": _text(video_result.get("task_id")),
            })
            output_asset_refs.append(dict(video_asset_ref))
            generated_asset_saved = True
            # Bind the card to the owner-scoped message+hash API. The API checks
            # the authenticated owner, stored output role and SHA-256 and supports
            # byte ranges for native video playback/seeking.
            scene_contract_for_video = result.get("scene_contract") if isinstance(result.get("scene_contract"), dict) else {}
            block_lists = [
                scene_contract_for_video.get("render_blocks"),
                result.get("render_blocks"),
                response.render_blocks,
            ]
            asset_pointer = {
                key: video_asset_ref.get(key)
                for key in ("message_id", "sha256", "filename", "mime_type", "size_bytes", "output_type")
                if video_asset_ref.get(key) is not None
            }
            for blocks_for_video in block_lists:
                if not isinstance(blocks_for_video, list):
                    continue
                for candidate_block in blocks_for_video:
                    if not isinstance(candidate_block, dict):
                        continue
                    if _text(candidate_block.get("type") or candidate_block.get("artifact_type")).lower() != "video":
                        continue
                    video_payload = candidate_block.get("payload") if isinstance(candidate_block.get("payload"), dict) else {}
                    video_payload["asset_ref"] = dict(asset_pointer)
                    video_payload["size_bytes"] = len(generated_video_bytes)
                    video_payload["mime_type"] = "video/mp4"
                    candidate_block["payload"] = video_payload
                    candidate_block["asset_ref"] = dict(asset_pointer)
                    candidate_block["filename"] = generated_video_name
                    candidate_block["mime_type"] = "video/mp4"
            result["scene_contract"] = scene_contract_for_video
        else:
            # A success card is never allowed without a bounded, persistable MP4.
            video_asset_ref = None
            generated_asset_saved = False
            _apr_timing_log(
                "free_video_asset_rejected", None,
                reason="missing_or_over_25_mib", size_bytes=len(generated_video_bytes),
            )

    # Save code/file output as a separately versioned asset paired to this turn.
    # A visible CodeBlock remains in SceneContract; this binary/text asset lets
    # later CONTINUE requests retrieve the exact source rather than its summary.
    code_blocks = [block for block in normalized_blocks if isinstance(block, dict) and str(block.get("type") or "").lower() == "code"]
    explicit_file_outputs = any(
        isinstance(artifact, dict)
        and _text(artifact.get("type") or artifact.get("artifact_type")).lower() in {"file", "document", "text_file", "code_file"}
        for artifact in (raw_artifacts or [])
    )
    should_persist_code = bool(
        (interpretation.get("intent") or {}).get("wants_code")
        or (interpretation.get("intent") or {}).get("wants_file")
        or code_blocks
        or explicit_file_outputs
    )
    if should_persist_code:
        seen_source_hashes: set[str] = set()
        retained_generated_file_bytes = 0
        generated_file_retention_budget = 4 * 1024 * 1024
        # hashlib is imported at module scope. Do not import it again inside
        # execute(): that would make it a local variable for the entire function
        # and break image hashing earlier in the same request (UnboundLocalError).
        for block_index, block in enumerate(code_blocks[:4], 1):
            extracted = _source_code_from_block(block)
            if not extracted:
                continue
            code_text, language, extension = extracted
            code_bytes = code_text.encode("utf-8")
            source_hash = hashlib.sha256(code_bytes).hexdigest()
            if source_hash in seen_source_hashes:
                continue
            filename = _text(block.get("filename")) or f"april-output-{identity['message_id'][-10:]}-{block_index}.{extension}"
            # Keep a bounded exact copy in this same 12-hour dialogue row. The
            # visible CodeBlock is unchanged; the source payload allows later
            # turns to inspect, patch or extend the exact code April produced.
            if len(code_bytes) <= 1024 * 1024 and retained_generated_file_bytes + len(code_bytes) <= generated_file_retention_budget:
                durable_asset_payloads.append({
                    "kind": "text_file", "mime_type": "text/plain; charset=utf-8",
                    "asset_role": "april_output", "output_type": "code",
                    "filename": filename[:240], "message_id": identity["message_id"],
                    "size_bytes": len(code_bytes), "sha256": source_hash,
                    "source_type": "april_generated", "language": language,
                    "analysis_summary": f"April-generated {language} source artifact: {filename}"[:1200],
                    "text_content": code_text[:48000],
                    "content_base64": base64.b64encode(code_bytes).decode("ascii"),
                })
                output_asset_refs.append({
                    "filename": filename[:240], "kind": "text_file", "mime_type": "text/plain",
                    "asset_role": "april_output", "output_type": "code",
                    "message_id": identity["message_id"], "sha256": source_hash,
                    "size_bytes": len(code_bytes), "language": language,
                })
                seen_source_hashes.add(source_hash)
                retained_generated_file_bytes += len(code_bytes)

        # Persist content-bearing FileDeliveryBlocks as real turn-scoped assets.
        # Some provider replies emit a typed `file` render block without adding
        # a parallel entry to `artifacts`; relying only on raw_artifacts leaves
        # the visible file card without an authenticated download reference.
        file_render_blocks = [
            block for block in normalized_blocks
            if isinstance(block, dict) and str(block.get("type") or block.get("artifact_type") or "").lower()
            in {"file", "document", "text_file", "code_file"}
        ]

        def _file_block_payload(block: dict[str, Any]) -> dict[str, Any]:
            merged: dict[str, Any] = {}
            candidates: list[Any] = []
            artifact = block.get("artifact") if isinstance(block.get("artifact"), dict) else {}
            candidates.extend((artifact.get("payload"), artifact.get("artifact_payload")))
            presentation = block.get("presentation") if isinstance(block.get("presentation"), dict) else {}
            for key in ("payload", "payload_contract", "artifact_payload"):
                envelope = presentation.get(key)
                if isinstance(envelope, dict):
                    candidates.extend((envelope.get("payload"), envelope))
            for key in ("render_signal", "signal", "room_signal", "presentation_signal"):
                envelope = block.get(key)
                if isinstance(envelope, dict):
                    candidates.extend((envelope.get("payload"), envelope.get("payload_contract"), envelope.get("artifact_payload")))
            data = block.get("data")
            if isinstance(data, dict):
                candidates.extend((data.get("payload"), data))
            candidates.extend((block.get("payload_contract"), block.get("payload"), block))
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                nested = candidate.get("payload") if isinstance(candidate.get("payload"), dict) else None
                if nested:
                    merged.update(candidate)
                    merged.update(nested)
                else:
                    merged.update(candidate)
            return merged

        for file_index, file_block in enumerate(file_render_blocks[:6], 1):
            file_payload = _file_block_payload(file_block)
            filename = _text(file_payload.get("filename") or file_payload.get("name") or file_payload.get("title") or file_block.get("filename"))
            if not filename:
                filename = f"april-output-{identity['message_id'][-10:]}-{file_index}.txt"
            mime = _text(file_payload.get("mime_type") or file_payload.get("content_type") or "text/plain; charset=utf-8")
            file_bytes = b""
            text_content = ""
            body_value = file_payload.get("content") or file_payload.get("text") or file_payload.get("code")
            if isinstance(body_value, str) and body_value.strip():
                text_content = body_value
                file_bytes = body_value.encode("utf-8")
            data_uri = file_payload.get("data_uri") or file_payload.get("file_data_uri")
            encoded = file_payload.get("file_base64") or file_payload.get("base64") or file_payload.get("b64_json")
            try:
                if isinstance(data_uri, str) and data_uri.startswith("data:") and ";base64," in data_uri:
                    header, b64 = data_uri.split(",", 1)
                    file_bytes = base64.b64decode(b64, validate=True)
                    mime = header[5:].split(";", 1)[0] or mime
                    if mime.startswith("text/"):
                        text_content = file_bytes.decode("utf-8", errors="replace")
                elif isinstance(encoded, str) and encoded:
                    file_bytes = base64.b64decode(encoded, validate=True)
                    if mime.startswith("text/"):
                        text_content = file_bytes.decode("utf-8", errors="replace")
            except Exception:
                file_bytes = b""
            if not file_bytes or len(file_bytes) > 10 * 1024 * 1024:
                continue
            source_hash = hashlib.sha256(file_bytes).hexdigest()
            # A matching CodeBlock is already persisted under output_type=code;
            # C_FILE_DELIVERY_ROOM will bind that exact hash to the file card.
            if source_hash in seen_source_hashes:
                continue
            extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
            text_extensions = {"txt", "py", "js", "ts", "tsx", "jsx", "json", "sql", "sh", "html", "css", "yml", "yaml", "toml", "md", "xml", "csv"}
            is_text_file = mime.startswith("text/") or mime in {"application/json", "application/xml"} or extension in text_extensions
            if is_text_file and not text_content:
                try:
                    decoded = file_bytes.decode("utf-8")
                    if "\x00" not in decoded:
                        text_content = decoded
                except UnicodeDecodeError:
                    pass
            if len(file_bytes) <= 2 * 1024 * 1024 and retained_generated_file_bytes + len(file_bytes) <= generated_file_retention_budget:
                kind = "text_file" if is_text_file else "file"
                durable_asset_payloads.append({
                    "kind": kind, "mime_type": mime,
                    "asset_role": "april_output", "output_type": "file",
                    "filename": filename[:240], "message_id": identity["message_id"],
                    "size_bytes": len(file_bytes), "sha256": source_hash,
                    "source_type": "april_generated",
                    "analysis_summary": f"April-generated file render artifact: {filename}"[:1200],
                    "text_content": text_content[:48000] if kind == "text_file" else "",
                    "content_base64": base64.b64encode(file_bytes).decode("ascii"),
                })
                output_asset_refs.append({
                    "filename": filename[:240], "kind": kind, "mime_type": mime,
                    "asset_role": "april_output", "output_type": "file",
                    "message_id": identity["message_id"], "sha256": source_hash,
                    "size_bytes": len(file_bytes),
                })
                seen_source_hashes.add(source_hash)
                retained_generated_file_bytes += len(file_bytes)

        # Persist explicit file artifacts as actual bytes/text, not only as a
        # caption in JSONB. Do not duplicate an already-saved CodeBlock.
        for artifact_index, artifact in enumerate((raw_artifacts or [])[:6], 1):
            if not isinstance(artifact, dict):
                continue
            artifact_type = _text(artifact.get("type") or artifact.get("artifact_type")).lower()
            if artifact_type not in {"file", "document", "text_file", "code_file"}:
                continue
            filename = _text(artifact.get("filename") or artifact.get("name") or f"april-output-{identity['message_id'][-10:]}-{artifact_index}.txt")
            mime = _text(artifact.get("mime_type") or artifact.get("content_type") or "text/plain")
            body_value = artifact.get("content") or artifact.get("text") or artifact.get("code")
            file_bytes = b""
            text_content = ""
            if isinstance(body_value, str) and body_value.strip():
                text_content = body_value
                file_bytes = body_value.encode("utf-8")
            encoded = artifact.get("file_base64") or artifact.get("base64") or artifact.get("b64_json")
            data_uri = artifact.get("data_uri") or artifact.get("file_data_uri")
            try:
                if isinstance(data_uri, str) and data_uri.startswith("data:") and ";base64," in data_uri:
                    header, b64 = data_uri.split(",", 1)
                    file_bytes = base64.b64decode(b64, validate=True)
                    mime = header[5:].split(";", 1)[0] or mime
                    if mime.startswith("text/"):
                        text_content = file_bytes.decode("utf-8", errors="replace")
                elif isinstance(encoded, str) and encoded:
                    file_bytes = base64.b64decode(encoded, validate=True)
                    if mime.startswith("text/"):
                        text_content = file_bytes.decode("utf-8", errors="replace")
            except Exception:
                file_bytes = b""
            if not file_bytes or len(file_bytes) > 10 * 1024 * 1024:
                continue
            source_hash = hashlib.sha256(file_bytes).hexdigest()
            if source_hash in seen_source_hashes:
                continue
            # Preserve small generated files as exact turn-scoped assets. Keep a
            # per-turn cap so Free memory remains bounded and automatically ages
            # out with the existing dialogue retention window.
            if len(file_bytes) <= 2 * 1024 * 1024 and retained_generated_file_bytes + len(file_bytes) <= generated_file_retention_budget:
                kind = "text_file" if (mime.startswith("text/") or mime in {"application/json", "application/xml"}) else "file"
                durable_asset_payloads.append({
                    "kind": kind, "mime_type": mime,
                    "asset_role": "april_output", "output_type": "file",
                    "filename": filename[:240], "message_id": identity["message_id"],
                    "size_bytes": len(file_bytes), "sha256": source_hash,
                    "source_type": "april_generated",
                    "analysis_summary": f"April-generated file artifact: {filename}"[:1200],
                    "text_content": text_content[:48000] if kind == "text_file" else "",
                    "content_base64": base64.b64encode(file_bytes).decode("ascii"),
                })
                output_asset_refs.append({
                    "filename": filename[:240], "kind": kind, "mime_type": mime,
                    "asset_role": "april_output", "output_type": "file",
                    "message_id": identity["message_id"], "sha256": source_hash,
                    "size_bytes": len(file_bytes),
                })
                retained_generated_file_bytes += len(file_bytes)

    _apr_timing_log("output_asset_persist", output_asset_persist_started,
        generated_asset_saved=generated_asset_saved, output_asset_refs=len(output_asset_refs))

    # Make the current Scene carry asset pointers and retrieval evidence as well
    # as the renderer blocks; no data URI or private file bytes enter the Scene.
    scene_contract = result.get("scene_contract") if isinstance(result.get("scene_contract"), dict) else {}
    plan_intent = interpretation.get("intent") if isinstance(interpretation.get("intent"), dict) else {}
    requested_for_delivery = list(plan_intent.get("requested_outputs") or request.requested_outputs or [])
    if plan_intent.get("wants_copy") and "copy" not in requested_for_delivery:
        requested_for_delivery.append("copy")
    if plan_intent.get("wants_file") and "file" not in requested_for_delivery:
        requested_for_delivery.append("file")
    source_render_blocks = scene_contract.get("render_blocks") or result.get("render_blocks") or response.render_blocks or []
    render_reference_context = dialogue_context
    if not (isinstance(render_reference_context.get("explicit_render_reference"), dict) and render_reference_context.get("explicit_render_reference")):
        render_reference_context = next((
            context for context in question_contexts
            if isinstance(context, dict)
            and isinstance(context.get("explicit_render_reference"), dict)
            and context.get("explicit_render_reference")
        ), render_reference_context)
    source_render_blocks = _restore_referenced_scene_render_blocks(
        uid, identity, render_reference_context, source_render_blocks, requested_for_delivery,
        current_request=original or current_text,
    )
    source_render_blocks = attach_copy_block(source_render_blocks, requested_for_delivery, answer)
    delivery_blocks, attached_file_blocks = attach_file_delivery_blocks(
        source_render_blocks,
        output_asset_refs,
        requested_for_delivery,
        file_delivery_mode=str(plan_intent.get("file_delivery_mode") or "with_inline"),
        language=str(display_language or "en"),
        message_id=str(identity.get("message_id") or ""),
    )
    if delivery_blocks:
        scene_contract["render_blocks"] = delivery_blocks
        result["render_blocks"] = delivery_blocks
        response.render_blocks = delivery_blocks
        if attached_file_blocks and str(plan_intent.get("file_delivery_mode") or "").lower() == "file_only":
            notice_block = next((b for b in delivery_blocks if str(b.get("type") or "").lower() == "text"), {})
            notice = str(notice_block.get("content") or "The file is ready.")
            answer = notice
            response.answer = notice
            response.content = notice
            response.summary = notice
            response.response = notice
            result["answer"] = notice
            result["content"] = notice
            result["summary"] = notice
        # When a CSV is folded into a TableBlock's second XLSX worksheet,
        # synchronize the top-level answer with the corrected visible text.
        # This keeps the chat bubble, persisted answer, and SceneContract aligned.
        has_table_details_sheet = False
        for delivery_block in delivery_blocks:
            block_type = str(delivery_block.get("type") or delivery_block.get("artifact_type") or "").lower()
            if block_type != "table":
                continue
            table_payload = delivery_block.get("payload") if isinstance(delivery_block.get("payload"), dict) else {}
            additional_sheets = delivery_block.get("additional_sheets")
            if not isinstance(additional_sheets, list) or not additional_sheets:
                additional_sheets = table_payload.get("additional_sheets")
            if isinstance(additional_sheets, list) and additional_sheets:
                has_table_details_sheet = True
                break
        if has_table_details_sheet:
            text_block = next(
                (b for b in delivery_blocks if str(b.get("type") or b.get("artifact_type") or "").lower() in {"text", "markdown", "message", "message_text", "answer"}),
                {},
            )
            synchronized_text = str(text_block.get("content") or answer)
            answer = synchronized_text
            response.answer = synchronized_text
            response.content = synchronized_text
            response.summary = synchronized_text
            response.response = synchronized_text
            result["answer"] = synchronized_text
            result["content"] = synchronized_text
            result["summary"] = synchronized_text
    scene_meta = scene_contract.get("metadata") if isinstance(scene_contract.get("metadata"), dict) else {}
    # Persist a small, non-binary branch manifest in the same canonical
    # SceneContract as the renderer artifacts. State Manager reads this manifest
    # on later turns so topic/branch origin and artifact lineage stay attached.
    state_source = transition_source_pair or (
        dialogue_context.get("anchor") if isinstance(dialogue_context.get("anchor"), dict) else {}
    )
    if not isinstance(state_source, dict):
        state_source = {}
    state_source_artifacts = []
    for artifact in (state_source.get("assistant_artifact_index") or [])[:8]:
        if not isinstance(artifact, dict):
            continue
        state_source_artifacts.append({
            key: artifact.get(key)
            for key in (
                "kind", "type", "artifact_type", "output_type", "title", "label", "summary",
                "filename", "mime_type", "renderer", "viewer", "asset_id", "artifact_id",
                "id", "message_id", "source_message_id", "asset_role", "operation",
                "structured_preview", "language",
            )
            if artifact.get(key) not in (None, "", [], {})
        })
    source_message_id = _text(
        transition_previous.get("message_id")
        or state_source.get("message_id")
    )[:120]
    branch_is_continuing = bool(sync_active_branch and source_message_id)
    topic_origin_message_id = _text(
        state_source.get("topic_origin_message_id")
        or state_source.get("origin_message_id")
        or (source_message_id if branch_is_continuing else identity.get("message_id"))
    )[:120]
    dialogue_state_manifest = {
        "schema": "april_dialogue_scene_state_v1",
        "relation": "CONTINUE" if branch_is_continuing else _text(dialogue_context.get("relation") or "NEW")[:24],
        "classification": transition_class or "NEW_TOPIC",
        "strategy": _text(transition_analysis.get("response_strategy") or "ANSWER_NEW_TOPIC")[:48],
        "topic": _text(state_source.get("topic") or dialogue_context.get("active_topic"))[:140],
        "topic_id": _text(state_source.get("topic_id") or state_source.get("selected_topic_id"))[:120],
        "branch_id": _text(state_source.get("branch_id") or state_source.get("active_branch_id"))[:120],
        "topic_origin_message_id": topic_origin_message_id,
        "branch_root_message_id": topic_origin_message_id,
        "source_message_id": source_message_id or _text(identity.get("message_id"))[:120],
        "last_message_id": _text(identity.get("message_id"))[:120],
        "same_dialog": bool(branch_is_continuing and transition_same_dialog),
        "active_branch_preserved": branch_is_continuing,
        "history_request": bool(explicit_history_request),
        "selected_message_ids": [
            _text(item.get("message_id"))[:120]
            for item in (dialogue_context.get("selected_pairs") or [])[:8]
            if isinstance(item, dict) and _text(item.get("message_id"))
        ],
        "source_artifact_index": state_source_artifacts,
    }
    scene_meta["dialogue_state"] = dialogue_state_manifest
    scene_meta["dialogue_assets"] = {
        "user_inputs": attachment_refs,
        "april_outputs": output_asset_refs,
        "pairing": {"user_id": uid, "dialog_id": identity["dialog_id"], "conversation_id": identity["conversation_id"], "message_id": identity["message_id"], "interpretation_id": identity["interpretation_id"]},
    }
    scene_contract["metadata"] = scene_meta
    result["scene_contract"] = scene_contract

    structured_request = _strip_inline_binary({
        "request_id": request.request_id,
        "goal": request.goal,
        "intent": dict(request.intent),
        "conversation": dict(request.conversation),
        "memory": dict(request.memory),
        "visual_context": safe_visual_context,
        "attachments": list(attachments or []),
        "attachment_index": attachment_index,
        "available_tools": list(request.available_tools),
        "requested_outputs": list(request.requested_outputs),
        "required_competencies": list(request.required_competencies),
        "required_artifacts": list(request.required_artifacts),
        "routing": dict(request.routing),
        "constraints": dict(request.constraints),
    })
    # Google Maps content is returned to the live client only. The dialogue
    # database retains the user's own query/endpoints and a deep link, not Places
    # names/addresses/ratings, route instructions, polylines, or the map URL.
    persisted_answer = response.answer
    persisted_render_blocks = list(
        (
            result.get("scene_contract")
            if isinstance(result.get("scene_contract"), dict)
            else {}
        ).get("render_blocks")
        or result.get("render_blocks")
        or response.render_blocks
        or []
    )
    persisted_artifacts = list(response.artifacts or [])
    persisted_scene_contract = deepcopy(result.get("scene_contract") or {})
    if isinstance(world_navigation_result, dict):
        try:
            from blocks.C_WORLD_ROOM import build_persistence_safe_turn
            safe_world_turn = build_persistence_safe_turn(world_navigation_result, display_language)
            persisted_answer = safe_world_turn["answer"]
            persisted_render_blocks = safe_world_turn["render_blocks"]
            persisted_artifacts = []
            if isinstance(persisted_scene_contract, dict):
                persisted_scene_contract["answer"] = persisted_answer
                persisted_scene_contract["content"] = persisted_answer
                persisted_scene_contract["render_blocks"] = deepcopy(persisted_render_blocks)
                persisted_scene_contract["blocks"] = deepcopy(persisted_render_blocks)
                persisted_scene_contract["artifacts"] = []
        except Exception as _world_history_sanitize_error:
            # Fail closed: never persist provider-derived Google content if the
            # sanitizer itself fails. Keep only a generic history notice.
            persisted_answer = "Карта или результаты поиска были показаны в сообщении; данные Google Maps не сохраняются в историю."
            persisted_render_blocks = [{
                "type": "text", "renderer": "MessageTextBlock", "viewer": "MessageTextBlock",
                "content": persisted_answer,
            }]
            persisted_artifacts = []
            if isinstance(persisted_scene_contract, dict):
                persisted_scene_contract["answer"] = persisted_answer
                persisted_scene_contract["content"] = persisted_answer
                persisted_scene_contract["render_blocks"] = deepcopy(persisted_render_blocks)
                persisted_scene_contract["blocks"] = deepcopy(persisted_render_blocks)
                persisted_scene_contract["artifacts"] = []
            _apr_timing_log("world_history_sanitize_fallback", None, error=type(_world_history_sanitize_error).__name__)

    structured_response = _strip_inline_binary({
        "answer": persisted_answer,
        "content": persisted_answer,
        "summary": persisted_answer[:180],
        "render_blocks": persisted_render_blocks,
        "artifacts": persisted_artifacts,
        "metadata": dict(response.metadata or {}),
        "scene_contract": persisted_scene_contract,
        "generated_asset_saved": generated_asset_saved,
        "asset_refs": {
            "source_inputs": attachment_refs,
            "april_outputs": output_asset_refs,
        },
        "dialogue_memory_record": (response.metadata or {}).get("dialogue_memory_record", {}),
    })

    pair_save_started = time.perf_counter()
    saved = save_dialogue_pair(
        uid,
        original or current_text,
        persisted_answer,
        created_at=message_created_at,
        retention_hours=12,
        turn_index=turn_index,
        user_en=current_text,
        april_en=(persisted_answer if isinstance(world_navigation_result, dict) else (_text(raw.get("internal_answer_en")) or answer)),
        language=display_language,
        relation=_text(dialogue_context.get("relation") or "NEW"),
        dialog_id=identity["dialog_id"],
        conversation_id=identity["conversation_id"],
        message_id=identity["message_id"],
        interpretation_id=identity["interpretation_id"],
        structured_request=structured_request,
        structured_response=structured_response,
        asset_payloads=durable_asset_payloads,
    )
    pair_save_ms = round((time.perf_counter() - pair_save_started) * 1000, 1)
    _apr_timing_log("dialogue_pair_persist", saved=bool(saved), elapsed_ms=pair_save_ms,
        answer_chars=len(answer), structured_request_fields=len(structured_request),
        structured_response_fields=len(structured_response), render_blocks=len(response.render_blocks or []),
        artifacts=len(response.artifacts or []), durable_asset_payloads=len(durable_asset_payloads))

    video_database_persist_failed = bool(video_asset_ref and not saved)
    if video_database_persist_failed:
        # The artifact endpoint resolves MP4 bytes through the persisted dialogue
        # pair. Never publish a VideoBlock whose owner-bound retrieval record did
        # not commit successfully.
        language_key = _text(display_language or "en").lower().replace("_", "-").split("-", 1)[0]
        persist_failure_copy = {
            "ru": "MP4 был создан, но база данных не подтвердила сохранение видеоартефакта. Поэтому April не прикрепляет недоступную видеокарточку. Проверьте подключение PostgreSQL и повторите запрос.",
            "uk": "MP4 було створено, але база даних не підтвердила збереження відеоартефакту. Тому April не додає недоступну відеокартку. Перевірте підключення PostgreSQL і повторіть запит.",
            "en": "The MP4 was generated, but the database did not confirm video artifact persistence. April will not attach an inaccessible video card. Check PostgreSQL connectivity and retry.",
        }
        answer = _localized_video_status(language_key, "persist_failed") or persist_failure_copy.get(language_key, persist_failure_copy["en"])
        response.answer = answer
        response.content = answer
        response.summary = answer[:180]
        response.response = answer
        response.render_blocks = [
            block for block in (response.render_blocks or [])
            if not isinstance(block, dict)
            or _text(block.get("type") or block.get("artifact_type")).lower() != "video"
        ]
        response.artifacts = [
            item for item in (response.artifacts or [])
            if not isinstance(item, dict)
            or _text(item.get("type") or item.get("artifact_type")).lower() != "video"
        ]
        scene_contract = result.get("scene_contract") if isinstance(result.get("scene_contract"), dict) else {}
        for block_field in ("render_blocks", "blocks"):
            if isinstance(scene_contract.get(block_field), list):
                scene_contract[block_field] = [
                    block for block in scene_contract[block_field]
                    if not isinstance(block, dict)
                    or _text(block.get("type") or block.get("artifact_type")).lower() != "video"
                ]
        scene_contract.setdefault("render_blocks", [])
        scene_contract["answer"] = answer
        scene_contract["content"] = answer
        result["scene_contract"] = scene_contract
        result["render_blocks"] = list(scene_contract["render_blocks"])
        result["answer"] = answer
        result["content"] = answer
        result["summary"] = answer[:180]
        result["artifacts"] = list(response.artifacts or [])
        generated_asset_saved = False
        result["generated_asset_saved"] = False
        output_asset_refs = [
            ref for ref in output_asset_refs
            if _text(ref.get("output_type")).lower() != "video"
        ]
        if isinstance(scene_contract.get("metadata"), dict):
            dialogue_assets = scene_contract["metadata"].get("dialogue_assets")
            if isinstance(dialogue_assets, dict):
                dialogue_assets["april_outputs"] = output_asset_refs
        video_asset_ref = None
        raw["answer"] = answer
        raw["content"] = answer
        raw["summary"] = answer[:180]
        raw["internal_answer_en"] = "C_VIDEO generated an MP4, but the database did not confirm durable artifact persistence."
        _apr_timing_log(
            "free_video_database_persist_failed", None,
            user_key=_apr_diag_ref(uid),
            message_key=_apr_diag_ref(identity.get("message_id")),
        )

    result.update(
        {
            "april_id": uid,
            "conversation_id": identity["conversation_id"],
            "dialog_id": identity["dialog_id"],
            "message_id": identity["message_id"],
            "interpretation_id": identity["interpretation_id"],
            "flow_id": identity["flow_id"],
            "processor_version": PROCESSOR_VERSION,
            "display_language": display_language,
            "internal_language": "en",
            "translation": translation or {},
            "memory_window_hours": 12,
            "memory_relation": dialogue_context.get("relation"),
            "memory_pair_count": int(dialogue_context.get("search", {}).get("total_pairs") or 0),
            "memory_selected_count": len(dialogue_context.get("selected_pairs") or []),
            "memory_saved": saved,
            "dialogue_assets_restored": restored_assets,
            "generated_asset_saved": generated_asset_saved,
            "video_generated": bool(video_asset_ref and video_asset_ref.get("sha256") and saved),
            "video_asset_ref": ({key: video_asset_ref.get(key) for key in ("message_id", "sha256", "filename", "mime_type", "size_bytes", "output_type") if video_asset_ref.get(key) is not None} if video_asset_ref else None),
            "free_media_limit_reached": bool(free_media_limit_reached),
            "free_media_edit_restricted": bool(free_media_edit_restricted),
            "dialogue_asset_refs": {"source_inputs": attachment_refs, "april_outputs": output_asset_refs},
            "interpretation": interpretation,
            "route": result.get("scene_contract", {}).get("metadata", {}).get("route", {}),
        }
    )
    _apr_timing_log("execute_total", pipeline_started, user_key=_apr_diag_ref(uid),
        dialog_key=_apr_diag_ref(identity.get("dialog_id")), message_key=_apr_diag_ref(identity.get("message_id")),
        relation=dialogue_context.get("relation"), answer_chars=len(answer), saved=bool(saved),
        provider_ms=provider_ms, restored_assets=len(restored_assets or []))
    return result


__all__ = ["execute", "PROCESSOR_VERSION", "CANONICAL_ROUTE"]
