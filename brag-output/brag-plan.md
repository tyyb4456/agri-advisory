# Brag Plan: Agri Advisory

## What is this app?
An AI advisory service on WhatsApp for smallholder farmers in Punjab, Pakistan. Farmers send a crop photo or question and get an answer in Urdu and English.

## The angle
Everyone brags about what their AI says. This one brags about what it is stopped from saying: code checks every reply for doses.

## Hook (0-3.3s)
A wheat leaf fills the frame and yellow rust spreads over it. A farmer's message in big Nastaliq: "What happened to my wheat?"

## Key moments
- The full-frame leaf shrinks and becomes the photo in a WhatsApp chat.
- The diagnosis arrives: yellow rust, moderate, high confidence.
- An AI draft says "Spray 200 ml per acre." The checker returns "dose". It is not sent.

## Outro
Agri Advisory. AI crop advice for smallholder farmers in Punjab, on WhatsApp.

## User flow worth showing
Send photo -> get diagnosis and advice -> ask for a dose -> get the safe reply.

## Tone
- Preset: polished, with the pace of default
- Direction: a calm product film with one tense moment

## Format: landscape 1920x1080, 30fps. Duration: 23.5s

## Visual identity
The project has no website, so the look comes from the subject: ripe-wheat yellow #F4B92B, leaf ink #12301F, rust #FF6A3D, chat colours. Bricolage Grotesque and Noto Nastaliq Urdu.

## Grounding
- Diagnosis values: the RUST fixture in tests/fakes.py.
- Dose question: evaluation/questions.example.jsonl.
- "dose" verdict: the real reply_problem() returns it for this exact draft.
- Safe reply: SAFE_REPLY in app/services/agent/safety.py, first sentence.
- The advice bubble is an illustration written to the prompt's rules, not a recorded model answer. It passes reply_problem().
- The leaf is computer-drawn. No real farmer, number or photo is shown.

## Audio
Vol. 12 by Sascha Ende (CC BY 4.0), low bed, fade under the end card. Sparse effects on visible actions.
Beat grid used: 0.56 rust, 3.27 shrink, 6.56 reply, 7.64/8.74/9.83 diagnosis rows, 10.93 (strong) dose question, 13.64 checker, 19.66 (strong) outro.
Audio-reactive: the light on the yellow ground follows music RMS, subtly.

## Storyboard
1. Hook, 0-3.27. Rust spreads, question on screen.
2. Photo becomes chat, 3.27-6.56. "Farmers send a crop photo on WhatsApp."
3. Answer, 6.56-10.93. "An AI advisor answers in Urdu and English." Diagnosis rows one by one.
4. Dose question, 10.93-13.64. "Then comes the risky question."
5. Checker, 13.64-19.66. Draft types, is struck, safe reply takes its place.
6. Outro, 19.66-23.5.
