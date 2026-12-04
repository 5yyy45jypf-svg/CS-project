import streamlit as st
st.set_page_config(page_title="StudyCrowd", page_icon="📚")

st.title("📚 StudyCrowd")
st.subheader("More study spaces for students at HSG")

st.write(
    "The library is often full, while other rooms on campus stay empty. "
    "StudyCrowd shows you which rooms are free and helps you find a place to study."
)

st.page_link(
    "pages/room_assignment_demo_v10.py",
    label="Find a study space now",
    icon="👉",
)

st.caption("Group 04.04")
