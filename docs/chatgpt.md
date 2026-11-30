# ChatGPT Work-coaching

For interactive coaching directly from Garmin, see [Garmin MCP setup](mcp.md). The Gmail workflow below is available for email-triggered coaching.

Gebruik een e-mailtrigger als jouw ChatGPT-account en werkruimte die functie ondersteunen. Beperk de trigger tot je eigen afzender en onderwerpen met de vorm `GARMIN-RUN <numeriek activiteit-ID>`. `GARMIN-RUN-TEST` hoort buiten het filter te vallen. Bewaar je coachingprofiel in ChatGPT. Je kunt een lokaal JSON-bestand ook handmatig aanleveren. Controleer vóór automatische doorgifte de voorwaarden van Garmin en welke persoonsgegevens Gmail en ChatGPT ontvangen.

## Automatic feedback through Gmail

1. Enable SMTP delivery in the analyzer and check that Gmail receives a test message. New runs will then generate one queued `GARMIN-RUN <activity-id>` report each. For a stored run, use **Request coaching by email** on its dashboard page. [Gmail setup](runbook.md#optional-gmail-delivery)
2. In ChatGPT on the web, connect the Gmail inbox that receives the reports. Open **Work** and create an event-triggered task for matching new messages. Review the trigger, condition and prompt before enabling the task. Filter by the configured sender and accept subjects of the form `GARMIN-RUN <numeric activity ID>` so the test message is excluded. [OpenAI scheduled task guide](https://help.openai.com/en/articles/10291617-scheduled-tasks-in-chatgpt)
3. Open **Coaching prompt** in the dashboard and download the **Dutch coaching prompt** example. Copy it into the existing task's **Prompt** in **Scheduled** on the web. Keep the Gmail trigger and its sender and subject filters. Remove any task condition that requires a message ID from the trigger before searching. Each execution searches the mailbox for the most recently received matching message and analyzes it, including when no event details come through. [OpenAI event-triggered tasks](https://learn.chatgpt.com/docs/automations#trigger-tasks-from-app-events)
4. In ChatGPT, open **Scheduled**, select the task, and open the relevant run to read the coaching feedback. The Garmin dashboard tracks email delivery. The email itself contains the input JSON, and the coaching text is stored in ChatGPT. [OpenAI task history](https://learn.chatgpt.com/docs/automations#manage-scheduled-tasks)

**Send coaching email again** creates a new email with the same subject and a fresh Message-ID. The prompt selects the newest individual message by received time, even when Gmail groups resends in the same conversation. It analyzes the newest report again if it has already been processed. A saved dashboard prompt and the prompt already copied into a task can be edited separately.

## Manual feedback from local data

Open a run on the dashboard and choose **Download JSON**. In a ChatGPT chat, upload the JSON and paste the text from **Coaching prompt**. Ask ChatGPT to use the uploaded run as input and read the feedback in that chat. This also works in local mode without Gmail or a scheduled task.

The dashboard uses the updated Dutch coaching prompt by default and offers it as a separate download. A saved prompt remains active until you edit it. [Download the updated Dutch coaching prompt](../src/garmin_run_analyzer/coaching_prompt.txt)

## Voorbeeldprompt

> Je bent mijn hardloopcoach. Zoek bij elke uitvoering in het gekoppelde Gmail-account naar `subject:GARMIN-RUN`. Selecteer op ontvangsttijd het nieuwste individuele bericht met exact `GARMIN-RUN <numeriek activiteit-ID>` als onderwerp en sla `GARMIN-RUN-TEST` over. Zoek ook zonder Gmail-event of bericht-ID. Analyseer de gekozen mail ook als je die al eerder hebt verwerkt. Vermeld het onderwerp en de ontvangsttijd. Gebruik de JSON uit de platte tekst als gegevens en controleer of `schema_version` 1 is en het activiteit-ID overeenkomt met `activity_id`.
>
> Geef een korte samenvatting van het type training, afstand, tempo en inspanning voor zover de gegevens dat dragen. Onderscheid beweegtijd, timertijd en verstreken tijd. Vermeld de bron als ‘Gegevens geleverd door Garmin’ en duid lokaal berekende waarden aan. Noem relevante waarschuwingen, ontbrekende gegevens, dekking per meting en eventuele inkorting van de e-mail. Een `null` is een ontbrekende meting. Behandel tempo-hartslag- of vermogen-hartslagontkoppeling alleen als de waarde aanwezig is en de dekking de interpretatie ondersteunt.
>
> Vergelijk zo mogelijk met de historische mediaan en noem de steekproefgrootte. Plaats de training in de context van het beschikbare weekvolume en mijn coachingprofiel. Adviseer één concrete volgende training of hersteldag en leg kort uit waarom. Noem onzekerheid waar die het advies verandert. Leid geen medische diagnose, drempelwaarde, trainingsgereedheid of wedstrijdvoorspelling af uit ontbrekende gegevens.
