"""Compatibility entrypoint for the Instagram group bot."""


import logging 
from dotenv import load_dotenv
import logging
from bot import run_bot

load_dotenv()

def main():
	run_bot()

if __name__ == "__main__":
	try:
		main()
	except KeyboardInterrupt:
		logging.getLogger("ig-gc-bot").info("Shutdown requested.")
