"""One process that holds the speech models, and what the voice service and the web server ask it.

`jarvisctl speech` (`server`) loads each voice, the noise removal and the web's wake word and
speech detection models once. The voice service, the web server, songs and `jarvisctl say` reach it
over a private Unix socket (`wire`, `client`). `engine` does the work; with
`audio.speech_process` off it runs inside the process that needs it instead. ADR 0069 records why.
"""
