# Wii Revival - punto de entrada (algunos hostings buscan main.py).
# Todo el portal y Wii FlashCade viven en servidor.py: no necesita Flask.
from servidor import main

if __name__ == "__main__":
    main()
