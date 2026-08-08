#!/usr/bin/env python3
"""
ChatGPT Web API Server (Thread-safe version)
Uses a single dedicated thread for all Playwright operations
"""
from flask import Flask, request, jsonify, Response, stream_with_context
from flask_cors import CORS
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
import threading
import queue
import time
import random
import logging
import json
import os
import sys

from profile_config import load_profile_path

app = Flask(__name__)
CORS(app)  # Enable CORS for all routes
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)

# Task queue for browser operations
task_queue = queue.Queue()
result_queue = queue.Queue()
is_ready = False
startup_error = None
browser_thread = None

def browser_worker():
    """Dedicated thread for all browser operations"""
    global is_ready, startup_error

    profile_path = load_profile_path()

    if not os.path.exists(profile_path):
        startup_error = (f"Profile not found at: {profile_path}. "
                         "Run: python3 manual_login.py")
        logging.error(f"❌ {startup_error}")
        return

    logging.info(f"Using profile: {profile_path}")

    playwright = None
    browser_context = None
    try:
        playwright = sync_playwright().start()

        browser_context = playwright.chromium.launch_persistent_context(
            profile_path,
            headless=False,
            viewport={"width": 1280, "height": 900},
            user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            args=[
                '--disable-blink-features=AutomationControlled',
                '--disable-dev-shm-usage',
                '--no-sandbox',
                '--disable-infobars'
            ]
        )

        # Mask navigator.webdriver in all pages
        browser_context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {
                get: () => undefined
            });
            Object.defineProperty(navigator, 'plugins', {
                get: () => [1, 2, 3, 4, 5]
            });
            Object.defineProperty(navigator, 'languages', {
                get: () => ['en-US', 'en']
            });
        """)

        page = browser_context.pages[0] if browser_context.pages else browser_context.new_page()

        logging.info("🌐 Navigating to ChatGPT...")
        page.goto("https://chat.openai.com", wait_until="domcontentloaded", timeout=30000)
        time.sleep(2)
    except Exception as e:
        startup_error = f"Browser failed to start: {e}"
        logging.error(f"❌ {startup_error}")
        # Don't strand a Chromium process if we got partway through startup.
        for closer in (getattr(browser_context, 'close', None),
                       getattr(playwright, 'stop', None)):
            try:
                if closer:
                    closer()
            except Exception:
                pass
        return

    # Check if chat interface is ready
    try:
        textarea = find_textarea(page, timeout=10)
        if textarea:
            is_ready = True
            logging.info("✅ Chat interface ready!")
        else:
            logging.warning("⚠️  Could not find textarea, but continuing...")
            is_ready = True  # Try anyway
    except Exception as e:
        logging.warning(f"⚠️  Initial check failed: {e}, but continuing...")
        is_ready = True

    # Process tasks from queue
    while True:
        try:
            task = task_queue.get()

            if task is None:  # Shutdown signal
                break

            task_type = task.get('type')

            if task_type == 'send_message':
                result = send_message(page, task['prompt'])
                result_queue.put(result)

            elif task_type == 'stream_message':
                send_message_stream(page, task['prompt'], task['chunk_queue'])

            elif task_type == 'new_chat':
                result = start_new_chat(page)
                result_queue.put(result)

        except Exception as e:
            logging.error(f"Error in browser worker: {e}")
            result_queue.put({"success": False, "error": str(e)})

    # Cleanup
    browser_context.close()
    playwright.stop()

def find_textarea(page, timeout=10):
    """Find the chat textarea"""
    start_time = time.time()

    selectors = [
        '#prompt-textarea',
        'div[contenteditable="true"]',
        'textarea[placeholder*="Message"]',
        'textarea[placeholder*="message"]',
        'textarea[data-id="root"]',
        'textarea[id*="prompt"]',
        'textarea'
    ]

    while time.time() - start_time < timeout:
        for selector in selectors:
            try:
                elements = page.locator(selector).all()
                for elem in elements:
                    if elem.is_visible():
                        return elem
            except Exception:
                pass
        time.sleep(0.2)

    return None

def send_message(page, prompt_text):
    """Send message and get response efficiently without fixed delays"""
    try:
        logging.info(f"📤 Sending: {prompt_text[:100]}...")

        # Find textarea
        textarea = find_textarea(page, timeout=15)
        if not textarea:
            return {"success": False, "error": "Could not find chat input"}

        # Fill input instantly
        textarea.click()
        textarea.fill(prompt_text)

        # Record assistant message count prior to sending
        prev_assistant_count = 0
        try:
            prev_assistant_count = len(page.locator('[data-message-author-role="assistant"]').all())
        except Exception:
            pass

        # Send message
        page.keyboard.press("Enter")
        logging.info("✓ Message sent, waiting for response...")

        stop_selectors = [
            'button[data-testid="stop-button"]',
            'button[data-testid*="stop"]',
            'button[aria-label*="Stop"]',
            'button[aria-label*="stop"]',
            'button[aria-label*="Stop generating"]',
            'button[aria-label*="Stop streaming"]'
        ]

        def is_stop_visible():
            for sel in stop_selectors:
                try:
                    btn = page.locator(sel).first
                    if btn and btn.is_visible():
                        return True
                except Exception:
                    pass
            return False

        def get_last_response():
            try:
                messages = page.locator('[data-message-author-role="assistant"]').all()
                if len(messages) > 0:
                    return messages[-1].inner_text().strip()
            except Exception:
                pass
            try:
                articles = page.locator('article').all()
                if len(articles) >= 2:
                    return articles[-1].inner_text().strip()
            except Exception:
                pass
            return None

        # Wait for streaming to start & finish dynamically
        start_time = time.time()
        max_timeout = 180
        last_text = ""
        stable_count = 0
        response_started = False

        while time.time() - start_time < max_timeout:
            time.sleep(0.3)
            current_text = get_last_response()
            stop_btn_active = is_stop_visible()

            if stop_btn_active:
                response_started = True

            if current_text and current_text != "":
                if not response_started:
                    try:
                        current_count = len(page.locator('[data-message-author-role="assistant"]').all())
                        if current_count > prev_assistant_count:
                            response_started = True
                    except Exception:
                        pass

                if current_text == last_text:
                    stable_count += 1
                else:
                    stable_count = 0
                    last_text = current_text
                    response_started = True

                # When text is stable for 3 checks (~0.9s) and stop button is not active, streaming is complete
                if response_started and stable_count >= 3 and not stop_btn_active:
                    logging.info("✓ Response complete!")
                    break
            else:
                stable_count = 0

        response_text = get_last_response()

        if not response_text:
            return {"success": False, "error": "Could not extract response"}

        logging.info(f"📥 Got response ({len(response_text)} chars)")

        return {
            "success": True,
            "response": response_text,
            "prompt": prompt_text
        }

    except Exception as e:
        logging.error(f"❌ Error: {e}")
        return {"success": False, "error": str(e)}

def send_message_stream(page, prompt_text, chunk_queue):
    """Send message and stream text chunks into chunk_queue as they arrive"""
    try:
        logging.info(f"📤 Streaming prompt: {prompt_text[:100]}...")

        # Find textarea
        textarea = find_textarea(page, timeout=15)
        if not textarea:
            chunk_queue.put({"type": "error", "error": "Could not find chat input"})
            return

        # Fill input instantly
        textarea.click()
        textarea.fill(prompt_text)

        # Record assistant message count prior to sending
        prev_assistant_count = 0
        try:
            prev_assistant_count = len(page.locator('[data-message-author-role="assistant"]').all())
        except Exception:
            pass

        # Send message
        page.keyboard.press("Enter")
        logging.info("✓ Message sent, streaming response...")

        stop_selectors = [
            'button[data-testid="stop-button"]',
            'button[data-testid*="stop"]',
            'button[aria-label*="Stop"]',
            'button[aria-label*="stop"]',
            'button[aria-label*="Stop generating"]',
            'button[aria-label*="Stop streaming"]'
        ]

        def is_stop_visible():
            for sel in stop_selectors:
                try:
                    btn = page.locator(sel).first
                    if btn and btn.is_visible():
                        return True
                except Exception:
                    pass
            return False

        def get_last_response():
            try:
                messages = page.locator('[data-message-author-role="assistant"]').all()
                if len(messages) > 0:
                    return messages[-1].inner_text()
            except Exception:
                pass
            try:
                articles = page.locator('article').all()
                if len(articles) >= 2:
                    return articles[-1].inner_text()
            except Exception:
                pass
            return ""

        start_time = time.time()
        max_timeout = 180
        sent_length = 0
        stable_count = 0
        response_started = False
        last_full_text = ""

        while time.time() - start_time < max_timeout:
            time.sleep(0.15)
            current_text = get_last_response()
            stop_btn_active = is_stop_visible()

            if stop_btn_active:
                response_started = True

            if current_text:
                if not response_started:
                    try:
                        current_count = len(page.locator('[data-message-author-role="assistant"]').all())
                        if current_count > prev_assistant_count:
                            response_started = True
                    except Exception:
                        pass

                if len(current_text) > sent_length:
                    new_chunk = current_text[sent_length:]
                    sent_length = len(current_text)
                    chunk_queue.put({"type": "chunk", "content": new_chunk})
                    stable_count = 0
                    last_full_text = current_text
                    response_started = True
                elif current_text == last_full_text and response_started:
                    stable_count += 1

                if response_started and stable_count >= 5 and not stop_btn_active:
                    if len(current_text) > sent_length:
                        new_chunk = current_text[sent_length:]
                        chunk_queue.put({"type": "chunk", "content": new_chunk})
                    logging.info("✓ Stream complete!")
                    break

        chunk_queue.put({"type": "end"})

    except Exception as e:
        logging.error(f"❌ Stream error: {e}")
        chunk_queue.put({"type": "error", "error": str(e)})

def start_new_chat(page):
    """Start a new chat"""
    try:
        logging.info("🔄 Starting new chat...")
        page.goto("https://chat.openai.com", wait_until="domcontentloaded")
        time.sleep(3)

        textarea = find_textarea(page, timeout=10)
        if textarea:
            return {"success": True, "message": "New chat started"}
        else:
            return {"success": False, "error": "Could not verify new chat"}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.route('/chat-stream', methods=['POST'])
def chat_stream():
    """Stream response from ChatGPT using Server-Sent Events (SSE)"""
    if not is_ready:
        return jsonify({"success": False, "error": "Server not ready"}), 503

    data = request.get_json()
    if not data or 'prompt' not in data:
        return jsonify({"success": False, "error": "Missing 'prompt' field"}), 400

    prompt = data['prompt']
    if not isinstance(prompt, str) or not prompt.strip():
        return jsonify({"success": False, "error": "Prompt must be non-empty string"}), 400

    chunk_q = queue.Queue()
    task_queue.put({'type': 'stream_message', 'prompt': prompt, 'chunk_queue': chunk_q})

    def generate():
        while True:
            try:
                item = chunk_q.get(timeout=180)
                item_type = item.get('type')
                if item_type == 'chunk':
                    payload = json.dumps({"chunk": item.get('content')})
                    yield f"data: {payload}\n\n"
                elif item_type == 'end':
                    yield "data: [DONE]\n\n"
                    break
                elif item_type == 'error':
                    payload = json.dumps({"error": item.get('error')})
                    yield f"data: {payload}\n\n"
                    break
            except queue.Empty:
                payload = json.dumps({"error": "Streaming timed out"})
                yield f"data: {payload}\n\n"
                break

    return Response(stream_with_context(generate()), mimetype='text/event-stream')

@app.route('/chat', methods=['POST'])
def chat():
    """Send a prompt to ChatGPT (supports stream=True option)"""
    if not is_ready:
        return jsonify({"success": False, "error": "Server not ready"}), 503

    data = request.get_json()
    if not data or 'prompt' not in data:
        return jsonify({"success": False, "error": "Missing 'prompt' field"}), 400

    if data.get('stream') is True:
        return chat_stream()

    prompt = data['prompt']
    if not isinstance(prompt, str) or not prompt.strip():
        return jsonify({"success": False, "error": "Prompt must be non-empty string"}), 400

    # Queue the task
    task_queue.put({'type': 'send_message', 'prompt': prompt})

    # Wait for result (with timeout)
    try:
        result = result_queue.get(timeout=200)  # 200 second timeout
        if result.get('success'):
            return jsonify(result), 200
        else:
            return jsonify(result), 500
    except queue.Empty:
        return jsonify({"success": False, "error": "Request timed out"}), 504

@app.route('/new-chat', methods=['POST'])
def new_chat():
    """Start a new chat"""
    if not is_ready:
        return jsonify({"success": False, "error": "Server not ready"}), 503

    task_queue.put({'type': 'new_chat'})

    try:
        result = result_queue.get(timeout=30)
        if result.get('success'):
            return jsonify(result), 200
        else:
            return jsonify(result), 500
    except queue.Empty:
        return jsonify({"success": False, "error": "Request timed out"}), 504

@app.route('/health', methods=['GET'])
def health():
    """Health check"""
    if startup_error:
        return jsonify({
            "status": "error",
            "ready": False,
            "error": startup_error
        }), 503

    return jsonify({
        "status": "running" if is_ready else "initializing",
        "ready": is_ready
    }), 200

@app.route('/status', methods=['GET'])
def status():
    """Server status"""
    return jsonify({
        "server": "running",
        "browser_ready": is_ready,
        "profile_path": load_profile_path(),
        "endpoints": {
            "chat": "POST /chat",
            "chat_stream": "POST /chat-stream",
            "new_chat": "POST /new-chat",
            "health": "GET /health",
            "status": "GET /status"
        }
    }), 200

if __name__ == '__main__':
    print("\n" + "="*60)
    print("ChatGPT API Server (Thread-Safe)")
    print("="*60)

    profile_path = load_profile_path()
    if not os.path.exists(profile_path):
        print(f"\n❌ No profile found at: {profile_path}")
        print("Please run: python3 manual_login.py")
        sys.exit(1)

    # Start browser worker thread
    browser_thread = threading.Thread(target=browser_worker, daemon=True)
    browser_thread.start()

    # Wait for browser to be ready — bail out if the worker died during startup
    # instead of spinning here forever.
    print("\nInitializing browser...")
    while not is_ready:
        if startup_error is not None or not browser_thread.is_alive():
            print(f"\n❌ {startup_error or 'Browser worker exited unexpectedly.'}")
            sys.exit(1)
        time.sleep(0.5)

    print("\n" + "="*60)
    print("🚀 Server is running on http://localhost:5001")
    print("="*60)
    print("\nEndpoints:")
    print("  POST http://localhost:5001/chat")
    print("  POST http://localhost:5001/chat-stream (SSE Streaming)")
    print("  POST http://localhost:5001/new-chat")
    print("  GET  http://localhost:5001/health")
    print("\nExample (Streaming):")
    print('  curl -X POST http://localhost:5001/chat-stream \\')
    print('       -H "Content-Type: application/json" \\')
    print('       -d \'{"prompt": "Tell me a story"}\'')
    print("\n" + "="*60 + "\n")

    try:
        app.run(host='0.0.0.0', port=5001, debug=False, threaded=True)
    except KeyboardInterrupt:
        print("\n\n🛑 Shutting down...")
        task_queue.put(None)  # Signal shutdown
        print("✓ Goodbye!")
